package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// writeContextRollout puts a rollout for threadID under a fresh CODEX_HOME whose last
// token_count reports used of window tokens, and returns its path.
func writeContextRollout(t *testing.T, threadID string, used, window int) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("CODEX_HOME", home)
	dir := filepath.Join(home, "sessions", "2026", "11", "02")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "rollout-2026-11-02T13-00-00-"+threadID+".jsonl")
	body := `{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":` +
		strconv.Itoa(used) + `},"model_context_window":` + strconv.Itoa(window) + `}}}` + "\n" +
		`{"type":"event_msg","payload":{"type":"token_count","info":null,"rate_limits":{}}}` + "\n"
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	rolloutPaths.Delete(threadID)
	return path
}

func TestRolloutContextUseSkipsTokenCountsWithoutInfo(t *testing.T) {
	path := writeContextRollout(t, "t-use", 400000, 475000)
	if used, window := rolloutContextUse(path); used != 400000 || window != 475000 {
		t.Fatal(used, window)
	}
	if used, window := rolloutContextUse(""); used != 0 || window != 0 {
		t.Fatal(used, window)
	}
}

// stubCompaction replaces the app-server call with one that blocks until the
// returned channel is closed.
func stubCompaction(t *testing.T) (release chan struct{}, calls *int) {
	t.Helper()
	release, calls = make(chan struct{}), new(int)
	old := runCompaction
	runCompaction = func(ctx context.Context, threadID, path, workingDir, model, systemPrompt string) error {
		*calls++
		<-release
		return nil
	}
	t.Cleanup(func() { runCompaction = old })
	return release, calls
}

func TestEnsureCompactionOnlyAboveThreshold(t *testing.T) {
	release, calls := stubCompaction(t)
	writeContextRollout(t, "t-low", 300000, 475000)
	if job := ensureCompaction("t-low", "", "", "", 0); job != nil {
		t.Fatal("63% of the window must not compact")
	}
	writeContextRollout(t, "t-high", 400000, 475000)
	job := ensureCompaction("t-high", "", "", "", 0)
	if job == nil {
		t.Fatal("84% of the window must compact")
	}
	if again := ensureCompaction("t-high", "", "", "", 0); again != job {
		t.Fatal("a running compaction is shared, not started twice")
	}
	close(release)
	<-job.done
	if *calls != 1 {
		t.Fatal(*calls)
	}
}

func TestEnsureCompactionHonorsMaxContextTokens(t *testing.T) {
	for _, tc := range []struct {
		name         string
		used, window int
		max          int
		want         bool
	}{
		{"below window share but at cap", 120000, 475000, 100000, true},
		{"below window share and cap", 90000, 475000, 100000, false},
		{"unknown window triggers at cap", 100000, 0, 100000, true},
		{"unknown window below cap", 90000, 0, 100000, false},
		{"no cap keeps window rule", 300000, 475000, 0, false},
		{"cap above window share keeps window rule", 400000, 475000, 500000, true},
		{"no window and no cap never compacts", 500000, 0, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			release, calls := stubCompaction(t)
			threadID := "t-cap"
			writeContextRollout(t, threadID, tc.used, tc.window)
			job := ensureCompaction(threadID, "", "", "", tc.max)
			if (job != nil) != tc.want {
				t.Fatalf("compaction started = %v, want %v (used=%d window=%d max=%d)", job != nil, tc.want, tc.used, tc.window, tc.max)
			}
			close(release)
			if job != nil {
				<-job.done
				if *calls != 1 {
					t.Fatalf("compaction calls = %d, want 1", *calls)
				}
			}
		})
	}
}

// The request's max_context_tokens reaches the handler's pre-turn compaction
// check: 120k is far below 80% of the 475k window but over the 100k cap.
func TestHandlerMaxContextTokensTriggersCompactionBeforeTurn(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, `/bin/cat >/dev/null
echo '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":80000},"model_context_window":475000}}}' >> "$ROLLOUT"
echo '{"type":"thread.started","thread_id":"t-handler-cap"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}'
echo '{"type":"turn.completed"}'
`)
	t.Setenv("ROLLOUT", writeContextRollout(t, "t-handler-cap", 120000, 475000))
	if err := threads.Set("s-handler-cap", "t-handler-cap"); err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int32
	old := runCompaction
	runCompaction = func(ctx context.Context, threadID, path, workingDir, model, systemPrompt string) error {
		calls.Add(1)
		return nil
	}
	t.Cleanup(func() { runCompaction = old })

	body := `{"model":"codex/gpt-6.2-sol","stream":true,"max_context_tokens":100000,"session_id":"s-handler-cap","messages":[{"role":"user","content":"hi"}]}`
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
	if !strings.Contains(rec.Body.String(), "answer") {
		t.Fatalf("turn did not finish after compaction: %s", rec.Body.String())
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("compactions = %d, want 1 (pre-turn at the max_context_tokens cap)", got)
	}
	_ = dir
}

func findUsageInSSE(t *testing.T, body string) *openai.UsageInfo {
	t.Helper()
	for _, line := range strings.Split(body, "\n") {
		if !strings.HasPrefix(line, "data: {") {
			continue
		}
		var chunk openai.ChatCompletionResponse
		if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &chunk); err != nil {
			t.Fatalf("bad SSE chunk %q: %v", line, err)
		}
		if chunk.Usage != nil {
			return chunk.Usage
		}
	}
	return nil
}

func TestCodexReportsLastRequestContextTokens(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			withSessionState(t)
			threadID := "t-ctx-stream"
			if !stream {
				threadID = "t-ctx-nonstream"
			}
			fakeCodex(t, `/bin/cat >/dev/null
echo '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":12345},"model_context_window":200000}}}' >> "$ROLLOUT"
echo '{"type":"thread.started","thread_id":"`+threadID+`"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}'
echo '{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":20,"output_tokens":5}}'
`)
			t.Setenv("ROLLOUT", writeContextRollout(t, threadID, 1000, 200000))
			rec := httptest.NewRecorder()
			input := codexInput{Args: []string{"exec", "--json", "-"}}
			if stream {
				handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "codex/gpt-6.2-sol", true, "", nil, "s-ctx", nil)
				usage := findUsageInSSE(t, rec.Body.String())
				if usage == nil || usage.ContextTokens != 12345 {
					t.Fatalf("usage = %+v, want x_context_tokens 12345; body:\n%s", usage, rec.Body.String())
				}
				if !strings.Contains(rec.Body.String(), `"x_context_tokens":12345`) {
					t.Fatalf("usage chunk missing x_context_tokens: %s", rec.Body.String())
				}
				return
			}
			handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "codex/gpt-6.2-sol", "", nil, "s-ctx-ns", nil)
			var resp openai.ChatCompletionResponse
			if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
				t.Fatalf("bad non-stream response: %v (%s)", err, rec.Body.String())
			}
			if resp.Usage == nil || resp.Usage.ContextTokens != 12345 {
				t.Fatalf("usage = %+v, want x_context_tokens 12345", resp.Usage)
			}
		})
	}
}

func TestLeavingClientDoesNotStopCompaction(t *testing.T) {
	release, _ := stubCompaction(t)
	writeContextRollout(t, "t-leave", 400000, 475000)
	job := ensureCompaction("t-leave", "", "", "", 0)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if awaitCompaction(ctx, job, nil) {
		t.Fatal("a gone client must stop waiting")
	}
	if ensureCompaction("t-leave", "", "", "", 0) != job {
		t.Fatal("the compaction must keep running for the next turn")
	}
	close(release)
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("must report completion")
	}
}

// codexWithAppServer answers `codex app-server` like codex-cli 0.164.0 does on
// a compaction (writing a fresh token_count to the rollout), and `codex exec`
// with a retry notice followed by a normal answer.
const codexWithAppServer = `if [ "$1" = app-server ]; then
  while read line; do
    case "$line" in
      *'"method":"initialize"'*) echo '{"id":1,"result":{}}' ;;
      *'"method":"thread/resume"'*) echo '{"id":2,"result":{}}' ;;
      *'"method":"thread/compact/start"'*)
        echo '{"id":3,"result":{}}'
        echo '{"method":"item/started","params":{"item":{"type":"contextCompaction","id":"c"}}}'
        echo '{"method":"error","params":{"message":"Reconnecting... 2/2"}}'
        echo '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":80000},"model_context_window":475000}}}' >> "$ROLLOUT"
        echo '{"method":"item/completed","params":{"item":{"type":"contextCompaction","id":"c"}}}'
        echo '{"method":"turn/completed","params":{"turn":{"status":"completed"}}}' ;;
    esac
  done
  exit 0
fi
/bin/cat >/dev/null
echo '{"type":"thread.started","thread_id":"t-stream"}'
echo '{"type":"error","message":"Reconnecting... 2/2 (stream disconnected before completion: websocket closed by server before response.completed)"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}'
echo '{"type":"turn.completed"}'
`

func TestStreamWaitsForCompactionWithNotice(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, codexWithAppServer)
	t.Setenv("ROLLOUT", writeContextRollout(t, "t-stream", 400000, 475000))
	rec := httptest.NewRecorder()
	input := codexInput{IsResume: true, Args: []string{"exec", "resume", "t-stream", "--json"}}
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "codex/gpt-6-astra", false, dir, nil, "s", nil)
	body := rec.Body.String()
	notice := strings.Index(body, "正在压缩上下文")
	answer := strings.Index(body, `"answer"`)
	if notice < 0 || answer < notice {
		t.Fatalf("want the notice before the answer:\n%s", body)
	}
	if strings.Contains(body, "[codex error]") || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("a retry notice is not a failure:\n%s", body)
	}
	// The rollout now reports a compacted context: nothing runs after the turn.
	if job := ensureCompaction("t-stream", dir, "", "", 0); job != nil {
		t.Fatal("compacted thread must not compact again")
	}
}

func TestNonStreamIgnoresRetryNotice(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, codexWithAppServer)
	rec := httptest.NewRecorder()
	handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), codexInput{}, "r", 1, "m", dir, nil, "s", nil)
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), "answer") {
		t.Fatal(rec.Code, rec.Body.String())
	}
}

func TestAppServerCompactionReportsTurnWithoutCompaction(t *testing.T) {
	fakeCodex(t, `while read line; do
  case "$line" in
    *'"method":"initialize"'*) echo '{"id":1,"result":{}}' ;;
    *'"method":"thread/resume"'*) echo '{"id":2,"result":{}}' ;;
    *'"method":"thread/compact/start"'*) echo '{"id":3,"result":{}}'; echo '{"method":"turn/completed","params":{"turn":{"status":"failed"}}}' ;;
  esac
done
`)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err := compactViaAppServer(ctx, "t", "", t.TempDir(), "", "")
	if err == nil || !strings.Contains(err.Error(), "without a compaction") {
		t.Fatal(err)
	}
}

func TestAppServerCompactionReportsRequestError(t *testing.T) {
	fakeCodex(t, `while read line; do
  case "$line" in
    *'"method":"initialize"'*) echo '{"id":1,"result":{}}' ;;
    *'"method":"thread/resume"'*) echo '{"id":2,"error":{"code":-32600,"message":"thread not found"}}' ;;
  esac
done
`)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := compactViaAppServer(ctx, "t", "", t.TempDir(), "", ""); err == nil || !strings.Contains(err.Error(), "thread not found") {
		t.Fatal(err)
	}
}

// Compacting drops the thread's developer instructions unless thread/resume
// brings them. The fake keeps that request in $RESUMELOG.
func TestAppServerCompactionSendsSystemPrompt(t *testing.T) {
	for name, prompt := range map[string]string{"with rules": "规则一：\"引号\"\n规则二：反斜杠 \\", "without rules": ""} {
		t.Run(name, func(t *testing.T) {
			fakeCodex(t, `while IFS= read -r line; do
  case "$line" in
    *'"method":"initialize"'*) echo '{"id":1,"result":{}}' ;;
    *'"method":"thread/resume"'*) printf '%s\n' "$line" > "$RESUMELOG"; echo '{"id":2,"result":{}}' ;;
    *'"method":"thread/compact/start"'*) echo '{"id":3,"result":{}}'; echo '{"method":"item/completed","params":{"item":{"type":"contextCompaction","id":"c"}}}' ;;
  esac
done
`)
			resumeLog := filepath.Join(t.TempDir(), "resume.json")
			t.Setenv("RESUMELOG", resumeLog)
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if err := compactViaAppServer(ctx, "t", "", t.TempDir(), "", prompt); err != nil {
				t.Fatal(err)
			}
			raw, err := os.ReadFile(resumeLog)
			if err != nil {
				t.Fatal(err)
			}
			var sent struct {
				Params map[string]any `json:"params"`
			}
			if err := json.Unmarshal(raw, &sent); err != nil {
				t.Fatal(err)
			}
			got, present := sent.Params["developerInstructions"]
			if present != (prompt != "") || present && got != prompt {
				t.Fatalf("present=%v developerInstructions=%v, want %q", present, got, prompt)
			}
		})
	}
}

func TestIsCodexRetryNotice(t *testing.T) {
	if !isCodexRetryNotice("Reconnecting... 5/5 (stream disconnected before completion: Broken pipe)") {
		t.Fatal("retry notice")
	}
	if isCodexRetryNotice("You’ve hit your usage limit.") {
		t.Fatal("real failure")
	}
}

func TestFailedCompactionIsNotRetriedRightAway(t *testing.T) {
	old := runCompaction
	runCompaction = func(ctx context.Context, threadID, path, workingDir, model, systemPrompt string) error {
		return context.DeadlineExceeded
	}
	t.Cleanup(func() { runCompaction = old })
	writeContextRollout(t, "t-fail", 400000, 475000)
	job := ensureCompaction("t-fail", "", "", "", 0)
	if job == nil {
		t.Fatal("must try once")
	}
	<-job.done
	if ensureCompaction("t-fail", "", "", "", 0) != nil {
		t.Fatal("a failed thread must not make the next turn wait again")
	}
}

// A compaction starts before or after a turn, streamed or not. Every time the
// thread gets the system prompt of that turn.
func TestCompactionGetsTheTurnsSystemPrompt(t *testing.T) {
	for _, stream := range []bool{true, false} {
		for name, used := range map[string][2]int{"before the turn": {400000, 80000}, "after the turn": {80000, 400000}} {
			t.Run(fmt.Sprintf("stream=%v %s", stream, name), func(t *testing.T) {
				withSessionState(t)
				fakeCodex(t, `/bin/cat >/dev/null
echo '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":'"$USED"'},"model_context_window":475000}}}' >> "$ROLLOUT"
echo '{"type":"thread.started","thread_id":"t-prompt"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"answer"}}'
echo '{"type":"turn.completed"}'
`)
				t.Setenv("ROLLOUT", writeContextRollout(t, "t-prompt", used[0], 475000))
				t.Setenv("USED", strconv.Itoa(used[1]))
				var prompts []string
				old := runCompaction
				runCompaction = func(ctx context.Context, threadID, path, workingDir, model, systemPrompt string) error {
					prompts = append(prompts, systemPrompt)
					return nil
				}
				t.Cleanup(func() { runCompaction = old })
				if err := threads.Set("s-prompt", "t-prompt"); err != nil {
					t.Fatal(err)
				}
				body := fmt.Sprintf(`{"model":"codex/gpt-6.2-sol","stream":%v,"session_id":"s-prompt","messages":[`+
					`{"role":"system","content":"RULES"},{"role":"user","content":"hi"}]}`, stream)
				rec := httptest.NewRecorder()
				chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
				if !strings.Contains(rec.Body.String(), "answer") {
					t.Fatal(rec.Body.String())
				}
				// The compaction after a turn outlives the request.
				compactMu.Lock()
				job := compactJobs["t-prompt"]
				compactMu.Unlock()
				if job != nil {
					<-job.done
				}
				if len(prompts) != 1 || prompts[0] != "RULES" {
					t.Fatalf("compactions got %q, want the turn's system prompt once", prompts)
				}
			})
		}
	}
}

func TestCompactionLogsOmitSystemPrompt(t *testing.T) {
	dir := fakeCodex(t, codexWithAppServer)
	t.Setenv("ROLLOUT", writeContextRollout(t, "t-log", 400000, 475000))
	t.Setenv("RELAY_DEBUG", "1")
	var buf bytes.Buffer
	log.SetOutput(&buf)
	defer log.SetOutput(os.Stderr)
	job := ensureCompaction("t-log", dir, "", "SYSTEM-PROMPT-MARKER", 0)
	if job == nil {
		t.Fatal("84% of the window must compact")
	}
	<-job.done
	if logs := buf.String(); !strings.Contains(logs, "done in") || strings.Contains(logs, "SYSTEM-PROMPT-MARKER") {
		t.Fatalf("want a finished compaction without the system prompt in the logs:\n%s", logs)
	}
}
