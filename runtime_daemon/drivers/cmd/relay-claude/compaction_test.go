package main

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func clearCompactionState(sessionIDs ...string) {
	compactMu.Lock()
	for _, id := range sessionIDs {
		delete(compactJobs, id)
		delete(compactFails, id)
	}
	compactMu.Unlock()
	sessionContextTokens.Lock()
	for _, id := range sessionIDs {
		delete(sessionContextTokens.m, id)
	}
	sessionContextTokens.Unlock()
}

func stubCompaction(t *testing.T, fn func(context.Context, string, string, string, map[string]string) (int, error)) *atomic.Int32 {
	t.Helper()
	var calls atomic.Int32
	old := runCompaction
	runCompaction = func(ctx context.Context, sessionID, workingDir, model string, envVars map[string]string) (int, error) {
		calls.Add(1)
		return fn(ctx, sessionID, workingDir, model, envVars)
	}
	t.Cleanup(func() { runCompaction = old })
	return &calls
}

func TestAssistantContextUsageIsTracked(t *testing.T) {
	const sid = "sess-usage"
	clearCompactionState(sid)
	parse := func(line string) claudeEvent {
		var ev claudeEvent
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatal(err)
		}
		return ev
	}
	noteAssistantContextUsage(sid, &[]claudeEvent{parse(`{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":100,"cache_read_input_tokens":900,"cache_creation_input_tokens":50}}}`)}[0])
	if got := sessionContextUsed(sid); got != 1050 {
		t.Fatalf("context tokens = %d, want 1050", got)
	}
	// A sub-agent message carries its own context, not the session's.
	sub := parse(`{"type":"assistant","parent_tool_use_id":"t1","message":{"usage":{"input_tokens":9}}}`)
	noteAssistantContextUsage(sid, &sub)
	if got := sessionContextUsed(sid); got != 1050 {
		t.Fatalf("sub-agent changed the session context: %d", got)
	}
	// A message without usage is not an observation.
	none := parse(`{"type":"assistant","message":{"content":[]}}`)
	noteAssistantContextUsage(sid, &none)
	if got := sessionContextUsed(sid); got != 1050 {
		t.Fatalf("message without usage changed the session context: %d", got)
	}
}

func TestCompactionSkippedWhenUnsetOrBelowThreshold(t *testing.T) {
	const sid = "sess-low"
	clearCompactionState(sid)
	calls := stubCompaction(t, func(context.Context, string, string, string, map[string]string) (int, error) {
		return 0, nil
	})
	setSessionContextTokens(sid, 1500)
	args := []string{"--resume", sid}

	// Omitted / zero limits have no effect even above any threshold.
	if job := compactionJobFor(args, sid, "", "m", 0, nil); job != nil {
		t.Fatal("max_context_tokens=0 must not compact")
	}
	if job := compactionJobFor(args, "", "", "m", 1000, nil); job != nil {
		t.Fatal("a fresh session must not compact")
	}
	if job := compactionJobFor([]string{"--resume", "src", "--fork-session", "--session-id", sid}, sid, "", "m", 1000, nil); job != nil {
		t.Fatal("a fork must not compact")
	}
	// A usage count below the requested limit does not trigger compaction.
	if job := compactionJobFor(args, sid, "", "m", 2000, nil); job != nil {
		t.Fatal("below the limit must not compact")
	}
	if got := sessionContextUsed(sid); got != 1500 {
		t.Fatalf("context tokens changed: %d", got)
	}
	if got := calls.Load(); got != 0 {
		t.Fatalf("compaction ran %d times", got)
	}
}

func TestCompactionRunsBeforeTurnAndResetsTokens(t *testing.T) {
	for name, tc := range map[string]struct {
		script     string
		wantTokens int
	}{
		"post tokens": {
			script:     `echo '{"type":"system","subtype":"compact_boundary","compact_metadata":{"pre_tokens":1500,"post_tokens":800}}'; echo '{"type":"result","subtype":"success","result":"Compacted"}'`,
			wantTokens: 800,
		},
		"no boundary": {
			script:     `echo '{"type":"result","subtype":"success","result":"Compacted"}'`,
			wantTokens: 0,
		},
	} {
		t.Run(name, func(t *testing.T) {
			const sid = "sess-high"
			clearCompactionState(sid)
			t.Cleanup(func() { clearCompactionState(sid) })
			dir := installRecordingClaude(t, `case " $* " in
*" /compact "*) `+tc.script+`; exit 0 ;;
esac
`+replyOK)
			setSessionContextTokens(sid, 1500)
			body := postChatRequest(t, "hi", map[string]any{
				"stream":             true,
				"session_id":         sid,
				"max_context_tokens": 1000,
			})
			notice := strings.Index(body, "正在压缩上下文")
			answer := strings.Index(body, `"ok"`)
			if notice < 0 || answer < notice {
				t.Fatalf("want compaction notice before the answer:\n%s", body)
			}
			launches := recordedLaunches(t, dir)
			if len(launches) != 2 {
				t.Fatalf("launches = %d, want compaction then turn: %q", len(launches), launches)
			}
			compact := launches[0]
			for _, want := range []string{"-p", "/compact", "--resume", sid, "--output-format", "stream-json", "--verbose"} {
				if !hasArg(compact, want) && flagValue(compact, want) != want {
					t.Fatalf("compaction args %q missing %q", compact, want)
				}
			}
			if flagValue(compact, "--model") != defaultModel {
				t.Fatalf("compaction model = %q, want %q", flagValue(compact, "--model"), defaultModel)
			}
			if hasArg(launches[1], "-p") || flagValue(launches[1], "--resume") != sid {
				t.Fatalf("second launch is not the user's resumed turn: %q", launches[1])
			}
			if got := sessionContextUsed(sid); got != tc.wantTokens {
				t.Fatalf("context tokens after compaction = %d, want %d", got, tc.wantTokens)
			}
		})
	}
}

func TestCompactionNoticeAndKeepalive(t *testing.T) {
	old := compactKeepalive
	compactKeepalive = 10 * time.Millisecond
	t.Cleanup(func() { compactKeepalive = old })

	job := &compactJob{done: make(chan struct{})}
	rec := httptest.NewRecorder()
	req := httptest.NewRequest("POST", "/", nil)
	result := make(chan bool, 1)
	go func() {
		result <- streamCompactionNotice(rec, req, rec, job, "c1", 1, "m")
	}()
	time.Sleep(40 * time.Millisecond)
	close(job.done)
	select {
	case ok := <-result:
		if !ok {
			t.Fatal("notice wait failed")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("notice wait did not return")
	}
	body := rec.Body.String()
	if !strings.Contains(body, "正在压缩上下文") {
		t.Fatalf("notice missing:\n%s", body)
	}
	if strings.Count(body, ": keepalive") == 0 {
		t.Fatalf("keepalive missing:\n%s", body)
	}

	// Leaving while compaction runs stops only the wait, not the job.
	job2 := &compactJob{done: make(chan struct{})}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if awaitCompaction(ctx, job2, nil) {
		t.Fatal("cancelled client must stop waiting")
	}
	select {
	case <-job2.done:
		t.Fatal("cancelling the wait closed the compaction job")
	default:
	}
	close(job2.done)
}

func TestFailedCompactionCooldownAndTurnProceeds(t *testing.T) {
	const sid = "sess-fail"
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })
	installRecordingClaude(t, replyOK)
	calls := stubCompaction(t, func(context.Context, string, string, string, map[string]string) (int, error) {
		return 0, context.DeadlineExceeded
	})
	setSessionContextTokens(sid, 5000)
	fields := map[string]any{
		"stream":             true,
		"session_id":         sid,
		"max_context_tokens": 1000,
	}
	if body := postChatRequest(t, "one", fields); !strings.Contains(body, `"ok"`) {
		t.Fatalf("failed compaction must not fail the turn:\n%s", body)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("compaction calls = %d, want 1", got)
	}
	if got := sessionContextUsed(sid); got != 5000 {
		t.Fatalf("failed compaction changed context tokens: %d", got)
	}
	compactMu.Lock()
	_, cooled := compactFails[sid]
	compactMu.Unlock()
	if !cooled {
		t.Fatal("failed compaction must record a cooldown")
	}
	if body := postChatRequest(t, "two", fields); !strings.Contains(body, `"ok"`) {
		t.Fatalf("second turn failed:\n%s", body)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("cooldown must skip compaction, calls = %d", got)
	}
}

func TestCompactionCooldownWhenPostTokensStillAboveLimit(t *testing.T) {
	const sid = "sess-stuck"
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })
	installRecordingClaude(t, replyOK)
	calls := stubCompaction(t, func(context.Context, string, string, string, map[string]string) (int, error) {
		return 1500, nil
	})
	setSessionContextTokens(sid, 2000)
	fields := map[string]any{
		"stream":             true,
		"session_id":         sid,
		"max_context_tokens": 1000,
	}
	if body := postChatRequest(t, "one", fields); !strings.Contains(body, `"ok"`) {
		t.Fatalf("first turn failed:\n%s", body)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("compaction calls = %d, want 1", got)
	}
	if got := sessionContextUsed(sid); got != 1500 {
		t.Fatalf("context tokens = %d, want post_tokens 1500", got)
	}
	compactMu.Lock()
	_, cooled := compactFails[sid]
	compactMu.Unlock()
	if !cooled {
		t.Fatal("post_tokens >= max_context_tokens must enter cooldown")
	}
	if body := postChatRequest(t, "two", fields); !strings.Contains(body, `"ok"`) {
		t.Fatalf("second turn failed:\n%s", body)
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("second turn must not compact again while post_tokens stays above the limit, calls = %d", got)
	}
}

func TestCompactionArgsEnvAndSystemPromptSnapshot(t *testing.T) {
	for name, tc := range map[string]struct {
		version      []int
		wantSnapshot bool
	}{
		"snapshot flag supported": {[]int{2, 1, 267}, true},
		"old CLI":                 {[]int{2, 1, 200}, false},
	} {
		t.Run(name, func(t *testing.T) {
			useVersion(t, tc.version)
			t.Setenv("CLAUDECODE", "1")
			dir := installRecordingClaude(t, `echo "FOO=$FOO" >> "$FAKE_DIR/compaction_env"
echo '{"type":"system","subtype":"compact_boundary","compact_metadata":{"post_tokens":12345}}'
echo '{"type":"result","subtype":"success","result":"Compacted"}'
`)
			workspace, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			got, err := compactViaClaudeCLI(context.Background(), "sess-cli", workspace, "claude-opus-5-6", map[string]string{"FOO": "bar"})
			if err != nil {
				t.Fatal(err)
			}
			if got != 12345 {
				t.Fatalf("post tokens = %d", got)
			}
			args := recordedLaunches(t, dir)[0]
			if !hasArg(args, "-p") || !hasArg(args, "/compact") || flagValue(args, "--resume") != "sess-cli" ||
				flagValue(args, "--output-format") != "stream-json" || !hasArg(args, "--verbose") ||
				flagValue(args, "--model") != "claude-opus-5-6" {
				t.Fatalf("compaction args = %q", args)
			}
			if hasArg(args, "--system-prompt-snapshot") != tc.wantSnapshot {
				t.Fatalf("snapshot flag = %v, want %v: %q", !tc.wantSnapshot, tc.wantSnapshot, args)
			}
			if tc.wantSnapshot && flagValue(args, "--system-prompt-snapshot") != "off" {
				t.Fatalf("snapshot value = %q", flagValue(args, "--system-prompt-snapshot"))
			}
			if cwd := recordedLines(t, dir, "cwd"); cwd[0] != workspace {
				t.Fatalf("cwd = %q, want %q", cwd[0], workspace)
			}
			env, err := os.ReadFile(filepath.Join(dir, "compaction_env"))
			if err != nil {
				t.Fatal(err)
			}
			if strings.TrimSpace(string(env)) != "FOO=bar" {
				t.Fatalf("compaction env = %q", env)
			}
			for _, e := range cleanEnv(map[string]string{"FOO": "bar"}) {
				if strings.HasPrefix(e, "CLAUDECODE=") {
					t.Fatalf("CLAUDECODE leaked into the child env: %q", e)
				}
			}
		})
	}
}

func TestAutoCompactWindowEnvPropagation(t *testing.T) {
	t.Setenv(autoCompactWindowEnv, "55555")
	for name, tc := range map[string]struct {
		max  any
		want string
	}{
		"omitted leaves inherited": {"", "55555"},
		"zero leaves inherited":    {0, "55555"},
		"below threshold":          {99999, "55555"},
		"at threshold":             {100000, "100000"},
		"above threshold":          {200000, "200000"},
	} {
		t.Run(name, func(t *testing.T) {
			dir := installRecordingClaude(t, `echo "${CLAUDE_CODE_AUTO_COMPACT_WINDOW-unset}" >> "$FAKE_DIR/acw"
`+replyOK)
			fields := map[string]any{}
			if tc.max != "" {
				fields["max_context_tokens"] = tc.max
			}
			if body := postChatRequest(t, "hi", fields); !strings.Contains(body, `"ok"`) {
				t.Fatalf("reply = %s", body)
			}
			raw, err := os.ReadFile(filepath.Join(dir, "acw"))
			if err != nil {
				t.Fatal(err)
			}
			lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
			if got := lines[len(lines)-1]; got != tc.want {
				t.Fatalf("CLAUDE_CODE_AUTO_COMPACT_WINDOW = %q, want %q", got, tc.want)
			}
		})
	}
}
