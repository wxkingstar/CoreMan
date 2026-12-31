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

func TestCompactionNeededThreshold(t *testing.T) {
	cases := []struct {
		name                     string
		used, window, maxContext int
		want                     bool
	}{
		{"unset below default ratio", 379999, 475000, 0, false},
		{"unset at default ratio", 380000, 475000, 0, true},
		{"unset unknown window", 400000, 0, 0, false},
		{"limit below default ratio below 85%", 169999, 475000, 200000, false},
		{"limit below default ratio at 85%", 170000, 475000, 200000, true},
		{"limit above default ratio below ratio", 379999, 475000, 500000, false},
		{"limit above default ratio at ratio", 380000, 475000, 500000, true},
		{"limit with unknown window below 85%", 169999, 0, 200000, false},
		{"limit with unknown window at 85%", 170000, 0, 200000, true},
		{"limit with unknown window zero used", 0, 0, 200000, false},
	}
	for _, c := range cases {
		if got := compactionNeeded(c.used, c.window, c.maxContext); got != c.want {
			t.Errorf("%s: compactionNeeded(%d, %d, %d)=%v, want %v", c.name, c.used, c.window, c.maxContext, got, c.want)
		}
	}
}

// A requested limit below the default 80% threshold compacts earlier (at 85%
// of the limit); a higher one never delays past the default threshold.
func TestEnsureCompactionHonorsMaxContextTokens(t *testing.T) {
	release, calls := stubCompaction(t)

	writeContextRollout(t, "t-max-high-low-use", 150000, 475000)
	if job := ensureCompaction("t-max-high-low-use", "", "", "", 500000); job != nil {
		t.Fatal("below 80% of the window must not compact even with a higher limit")
	}

	writeContextRollout(t, "t-max-early-low-use", 150000, 475000)
	if job := ensureCompaction("t-max-early-low-use", "", "", "", 200000); job != nil {
		t.Fatal("below 85% of the requested limit must not compact")
	}

	writeContextRollout(t, "t-max-early", 150000, 475000)
	job := ensureCompaction("t-max-early", "", "", "", 150000)
	if job == nil {
		t.Fatal("reaching 85% of the requested limit must compact before 80% of the window")
	}
	close(release)
	<-job.done
	if *calls != 1 {
		t.Fatal(*calls)
	}
}

// The relay triggers pre-turn compaction at 85% of max_context_tokens while
// the CLI's in-turn backstop keeps the full limit.
func TestPreTurnThresholdLeavesCLIBackstopAtFullLimit(t *testing.T) {
	const limit = 200000
	if got := driverCompactThreshold(limit); got != 170000 {
		t.Fatalf("driverCompactThreshold(%d)=%d, want 170000", limit, got)
	}
	if driverCompactThreshold(0) != 0 || driverCompactThreshold(-1) != 0 {
		t.Fatal("unset limit has no threshold")
	}
	release, _ := stubCompaction(t)
	writeContextRollout(t, "t-85-low", 169999, 1000000)
	if job := ensureCompaction("t-85-low", "", "", "", limit); job != nil {
		t.Fatal("below 85% must not compact")
	}
	writeContextRollout(t, "t-85-at", 170000, 1000000)
	job := ensureCompaction("t-85-at", "", "", "", limit)
	if job == nil {
		t.Fatal("85% must compact")
	}
	close(release)
	<-job.done

	req := &openai.ChatCompletionRequest{
		Messages:         []openai.ChatMessage{{Role: "user", Content: []byte(`"hi"`)}},
		MaxContextTokens: intPtr(limit),
	}
	in := buildCodexInput(req, "codex/gpt-5.4", "", "")
	want := "model_auto_compact_token_limit=200000"
	found := false
	for i := 0; i+1 < len(in.Args); i++ {
		if in.Args[i] == "-c" && in.Args[i+1] == want {
			found = true
		}
	}
	if !found {
		t.Fatalf("CLI backstop must keep the full limit: %v", in.Args)
	}
	if got := in.App.Config["model_auto_compact_token_limit"]; got != limit {
		t.Fatalf("thread config limit = %v, want %d", got, limit)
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
				fakeCodex(t, appServerStub(resumeAs("t-prompt"), `echo '{"type":"event_msg","payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":'"$USED"'},"model_context_window":475000}}}' >> "$ROLLOUT"
`+answerOn("t-prompt", "answer")))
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

func TestEnsureCompactionCooldownWhenPostTokensStillAboveLimit(t *testing.T) {
	t.Setenv("ROLLOUT", writeContextRollout(t, "t-floor", 150000, 1000000))
	var calls int
	prev := runCompaction
	runCompaction = func(_ context.Context, _, _, _, _, _ string) error {
		calls++
		// Rollout stays at 150000 (>= limit 120000) after compaction succeeds.
		return nil
	}
	t.Cleanup(func() {
		runCompaction = prev
		compactMu.Lock()
		delete(compactFails, "t-floor")
		delete(compactJobs, "t-floor")
		compactMu.Unlock()
	})

	job := ensureCompaction("t-floor", "", "", "", 120000)
	if job == nil {
		t.Fatal("first turn above maxContextTokens must compact")
	}
	<-job.done
	if calls != 1 {
		t.Fatalf("runCompaction called %d times, want 1", calls)
	}
	if next := ensureCompaction("t-floor", "", "", "", 120000); next != nil {
		t.Fatal("a thread still above maxContextTokens after compaction must cool down instead of looping every turn")
	}
}
