package main

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

// checkInstalledVersion is the check itself: TestMain replaces detectVersion
// for all other tests.
var checkInstalledVersion = detectVersion

// useInstalledVersion makes the driver ask the claude on PATH.
func useInstalledVersion(t *testing.T) {
	t.Helper()
	useVersion(t, nil)
	detectVersion = checkInstalledVersion
}

func liveFile(e *liveEnv, name string) string {
	data, _ := os.ReadFile(filepath.Join(e.dir, name))
	return string(data)
}

// The driver learns from the CLI itself whether it takes the flag that keeps
// an open session on today's rules, and passes it from the first turn on.
func TestInstalledCLIDecidesTheSnapshotFlag(t *testing.T) {
	rules := map[string]any{"messages": []map[string]string{{"role": "system", "content": "today's rules"}, {"role": "user", "content": "hello"}}}
	for _, tc := range []struct {
		name, answer string
		want         []int
		flag         bool
	}{
		{"current", `echo "2.1.353 (Claude Code)"`, []int{2, 1, 353}, true},
		{"too old", `echo "2.1.200 (Claude Code)"`, []int{2, 1, 200}, false},
		// What a failing CLI prints is not a version to go by.
		{"failing", `echo "2.1.353 crashed"; exit 1`, nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newLiveEnv(t)
			wrapLiveClaude(t, `if [ "$*" = --version ]; then `+tc.answer+`; exit; fi
echo "$*" >> "$FAKE_DIR/args"
exec "$CLI" "$@"
`)
			useInstalledVersion(t)
			if got := checkInstalledVersion(); !slices.Equal(got, tc.want) {
				t.Fatalf("version = %v, want %v", got, tc.want)
			}
			chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-rules", "u1", "", deadlineIn(time.Hour), rules))
			if body := chat.rest(5 * time.Second); !strings.Contains(body, "reply:Human: hello") {
				t.Fatalf("turn:\n%s", body)
			}
			args := liveFile(e, "args")
			if !strings.Contains(args, "today's rules") || strings.Contains(args, "--system-prompt-snapshot off") != tc.flag {
				t.Fatalf("flag passed = %v, want %v:\n%s", !tc.flag, tc.flag, args)
			}
		})
	}
}

func TestMissingCLIHasNoVersion(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	if got := checkInstalledVersion(); got != nil {
		t.Fatalf("version = %v without a claude on PATH", got)
	}
}

// The turn's variables carry the credentials of its tools. A turn with a
// deadline gets one more variable; it must not lose the others.
func TestTurnEnvironmentReachesTheCLI(t *testing.T) {
	vars := map[string]string{
		"DEMO_TOKEN":                  "demo-value",
		"COREMAN_COLLABORATION_URL":   "https://example.com/mcp",
		"COREMAN_COLLABORATION_TOKEN": "demo-collaboration",
	}
	for _, tc := range []struct {
		name     string
		deadline int64
	}{
		{"with a background phase", deadlineIn(time.Hour)},
		{"without", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "")
			e := newLiveEnv(t)
			wrapLiveClaude(t, `echo "$DEMO_TOKEN|$COREMAN_COLLABORATION_URL|$COREMAN_COLLABORATION_TOKEN" > "$FAKE_DIR/vars"
echo "$CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS" > "$FAKE_DIR/ceiling_ms"
exec "$CLI" "$@"
`)
			chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-env", "u1", "hello", tc.deadline, map[string]any{"env_vars": vars}))
			if body := chat.rest(5 * time.Second); !strings.Contains(body, "reply:Human: hello") {
				t.Fatalf("turn:\n%s", body)
			}
			if got := liveFile(e, "vars"); got != "demo-value|https://example.com/mcp|demo-collaboration\n" {
				t.Fatalf("variables in the CLI = %q", got)
			}
			ceiling := strings.TrimSpace(liveFile(e, "ceiling_ms"))
			if tc.deadline == 0 {
				if ceiling != "" {
					t.Fatalf("ceiling = %q without a deadline", ceiling)
				}
				return
			}
			// An hour and the five minutes on top, less the time the test took.
			if ms, _ := strconv.Atoi(ceiling); ms <= 3_600_000 || ms > 3_900_000 {
				t.Fatalf("ceiling = %q ms", ceiling)
			}
		})
	}
}

// The names below are the CLI's, written out here: the CLI ignores a variable
// it does not know, so a wrong one only shows as a missing task list.
func TestCLIIsStartedWithTheNamesItKnows(t *testing.T) {
	t.Setenv("CLAUDE_CODE_ENABLE_TODO_TOOLS", "")
	e := newLiveEnv(t)
	wrapLiveClaude(t, `echo "$CLAUDE_CODE_ENABLE_TODO_TOOLS" > "$FAKE_DIR/todo"
echo " $* " > "$FAKE_DIR/args"
exec "$CLI" "$@"
`)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-names", "u1", "hello", deadlineIn(time.Hour), nil))
	chat.rest(5 * time.Second)
	if got := liveFile(e, "todo"); got != "1\n" {
		t.Fatalf("CLAUDE_CODE_ENABLE_TODO_TOOLS = %q: the CLI offers no task list", got)
	}
	args := liveFile(e, "args")
	for _, want := range []string{"--replay-user-messages", "--input-format stream-json", "--output-format stream-json", "--permission-prompt-tool stdio", "--resume sess-names"} {
		if !strings.Contains(args, " "+want+" ") {
			t.Errorf("no %s in: %s", want, args)
		}
	}
}

// turnControls are the prompts for steering, stopping and asking. The same
// steps run against the fake CLI in every run and, opted in, the real one.
type turnControls struct {
	extra map[string]any
	// each ask starts a turn; busy is a sign in its stream that it is working.
	steerAsk, steerAdd, stopAsk, afterStop, questionAsk, answer string
	busy                                                        string
	wait                                                        time.Duration
}

// streamedReply joins the reply text of an SSE body.
func streamedReply(body string) string {
	var reply strings.Builder
	for _, line := range strings.Split(body, "\n") {
		var chunk struct {
			Choices []struct {
				Delta struct {
					Content string `json:"content"`
				} `json:"delta"`
			} `json:"choices"`
		}
		if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &chunk) == nil && len(chunk.Choices) > 0 {
			reply.WriteString(chunk.Choices[0].Delta.Content)
		}
	}
	return reply.String()
}

func (c turnControls) ask(e *liveEnv, ctx context.Context, sid, text string) *sseStream {
	return e.stream(ctx, "/v1/chat/completions", chatBody(sid, "u1", text, deadlineIn(15*time.Minute), c.extra))
}

func (c turnControls) steer(t *testing.T, e *liveEnv) {
	sid := newUUID()
	chat := c.ask(e, context.Background(), sid, c.steerAsk)
	chat.until(c.busy, c.wait)
	if code := e.steer(sid, "s1", c.steerAdd); code != http.StatusOK {
		t.Fatalf("steer status %d", code)
	}
	chat.until(`"steered":"s1"`, c.wait)
	if body := chat.rest(c.wait); !strings.Contains(streamedReply(body), "PONG7") {
		t.Fatalf("the added message was not taken in:\n%s", body)
	}
}

func (c turnControls) stop(t *testing.T, e *liveEnv) {
	sid := newUUID()
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	c.ask(e, ctx, sid, c.stopAsk).until(c.busy, c.wait)
	stop()
	// The session takes the next message only once the stopped process is gone.
	if body := c.ask(e, context.Background(), sid, c.afterStop).rest(c.wait); !strings.Contains(streamedReply(body), "PONG8") {
		t.Fatalf("message after the stop:\n%s", body)
	}
}

func (c turnControls) question(t *testing.T, e *liveEnv) {
	sid := newUUID()
	if body := c.ask(e, context.Background(), sid, c.questionAsk).rest(c.wait); !strings.Contains(body, `"name":"AskUserQuestion"`) || !strings.Contains(body, "RED") {
		t.Fatalf("no question:\n%s", body)
	}
	if body := c.ask(e, context.Background(), sid, c.answer).rest(c.wait); !strings.Contains(streamedReply(body), "RED") {
		t.Fatalf("reply to the answer:\n%s", body)
	}
}

func TestTurnControlSteps(t *testing.T) {
	fake := turnControls{
		steerAsk: "hang on", steerAdd: "PONG7", stopAsk: "hang on", afterStop: "PONG8",
		questionAsk: "ask me", answer: "RED", busy: "reply:", wait: 5 * time.Second,
	}
	e := newLiveEnv(t)
	wrapLiveClaude(t, `exec "$CLI" "$@"`)
	t.Run("steer", func(t *testing.T) { fake.steer(t, e) })
	t.Run("stop", func(t *testing.T) { fake.stop(t, e) })
	wrapLiveClaude(t, `if [ -e "$FAKE_DIR/asked" ]; then exec "$CLI" "$@"; fi
touch "$FAKE_DIR/asked"
printf '%s\n' '{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"q1","name":"AskUserQuestion"}}}'
printf '%s\n' '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"questions\":[{\"question\":\"RED or BLUE?\"}]}"}}}'
printf '%s\n' '{"type":"stream_event","event":{"type":"content_block_stop","index":0}}'
printf '%s\n' '{"type":"assistant","message":{"id":"m1","content":[]}}'
exec sleep 20
`)
	t.Run("question", func(t *testing.T) { fake.question(t, e) })
}

// TestRealClaudeTurnControls is the part TestLiveRealClaude leaves out. Opt in
// the same way (RELAY_CLAUDE_LIVE_IT=1) before the nodes get a new CLI: it
// shows whether the new version still steers, stops and asks as the driver
// expects.
func TestRealClaudeTurnControls(t *testing.T) {
	if os.Getenv("RELAY_CLAUDE_LIVE_IT") != "1" {
		t.Skip("set RELAY_CLAUDE_LIVE_IT=1 to run against the real claude CLI")
	}
	model := os.Getenv("RELAY_CLAUDE_LIVE_IT_MODEL")
	if model == "" {
		model = "claude-haiku-5-5"
	}
	path := os.Getenv("PATH")
	e := newLiveEnv(t)
	t.Setenv("PATH", path) // the real one, not the env's fake
	const sleep = "Run this command in the foreground with the Bash tool: python3 -c 'import time; time.sleep("
	c := turnControls{
		extra:       map[string]any{"model": model, "working_dir": t.TempDir()},
		steerAsk:    sleep + "10)'. While it runs I send you a word. When the command is done, reply with exactly that word.",
		steerAdd:    "The word is PONG7.",
		stopAsk:     sleep + "600)'. Then reply with the word done.",
		afterStop:   "Do not run anything. Reply with exactly the word PONG8.",
		questionAsk: "Use the AskUserQuestion tool now to ask me one question with the options RED and BLUE. Do nothing else.",
		answer:      "My answer: RED. Reply with exactly the word I chose, in capitals.",
		busy:        `"tool_calls"`,
		wait:        2 * time.Minute,
	}
	t.Run("steer", func(t *testing.T) { c.steer(t, e) })
	t.Run("stop", func(t *testing.T) { c.stop(t, e) })
	t.Run("question", func(t *testing.T) { c.question(t, e) })
}
