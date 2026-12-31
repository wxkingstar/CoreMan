package main

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"clawrelay-api/pkg/sessions"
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
	for _, id := range sessionIDs {
		if path := contextTokensPath(id); path != "" {
			_ = os.Remove(path)
		}
	}
}

func stubCompaction(t *testing.T, fn func(context.Context, string, string, string, map[string]string) (int, error)) *atomic.Int32 {
	t.Helper()
	var calls atomic.Int32
	old := runCompaction
	runCompaction = func(ctx context.Context, sessionID, workingDir, model string, envVars map[string]string, _ ...string) (int, error) {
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

// Pre-turn compaction triggers at 85% of max_context_tokens while
// CLAUDE_CODE_AUTO_COMPACT_WINDOW keeps the full limit as the in-turn backstop.
func TestPreTurnCompactionUses85PercentThreshold(t *testing.T) {
	const sid = "sess-85"
	const limit = 200000
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })

	if got := driverCompactThreshold(limit); got != 170000 {
		t.Fatalf("driverCompactThreshold(%d) = %d, want 170000", limit, got)
	}
	if got := driverCompactThreshold(0); got != 0 {
		t.Fatalf("driverCompactThreshold(0) = %d, want 0", got)
	}
	if got := withAutoCompactWindow(nil, limit)[autoCompactWindowEnv]; got != "200000" {
		t.Fatalf("%s = %q, want full limit 200000", autoCompactWindowEnv, got)
	}

	calls := stubCompaction(t, func(context.Context, string, string, string, map[string]string) (int, error) {
		return 80000, nil
	})
	setSessionContextTokens(sid, 169999)
	if job := ensureCompaction(sid, "", "m", limit, nil); job != nil {
		t.Fatal("below 85% must not compact")
	}
	setSessionContextTokens(sid, 170000)
	job := ensureCompaction(sid, "", "m", limit, nil)
	if job == nil {
		t.Fatal("at 85% must compact")
	}
	<-job.done
	if got := calls.Load(); got != 1 {
		t.Fatalf("compaction calls = %d, want 1", got)
	}
}

// When post-compaction tokens remain at or above the 85% threshold the session
// cools down instead of compacting on every turn.
func TestPostCompactionCooldownAbove85Percent(t *testing.T) {
	const sid = "sess-post-85"
	const limit = 200000
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })
	calls := stubCompaction(t, func(context.Context, string, string, string, map[string]string) (int, error) {
		return 170000, nil
	})
	setSessionContextTokens(sid, 180000)
	job := ensureCompaction(sid, "", "m", limit, nil)
	if job == nil {
		t.Fatal("above 85% must compact")
	}
	<-job.done
	compactMu.Lock()
	_, cooled := compactFails[sid]
	compactMu.Unlock()
	if !cooled {
		t.Fatal("post_tokens at 85% of the limit must enter cooldown")
	}
	if next := ensureCompaction(sid, "", "m", limit, nil); next != nil {
		t.Fatal("a cooled-down session must not compact again right away")
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("compaction calls = %d, want 1", got)
	}
}

// The latest context size survives losing the in-memory map (relay restart or
// sandbox recreation) by round-tripping through the session directory.
func TestContextTokensPersistAcrossRestart(t *testing.T) {
	const sid = "sess-persist"
	oldStore := sessionStore
	sessionStore = sessions.New(t.TempDir())
	t.Cleanup(func() { sessionStore = oldStore })
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })

	setSessionContextTokens(sid, 123456)
	if _, err := os.Stat(filepath.Join(sessionStore.AbsDir(), sid, contextTokensFile)); err != nil {
		t.Fatalf("context tokens file not written: %v", err)
	}
	// Drop memory as a restart would.
	sessionContextTokens.Lock()
	delete(sessionContextTokens.m, sid)
	sessionContextTokens.Unlock()
	if got := sessionContextUsed(sid); got != 123456 {
		t.Fatalf("sessionContextUsed after restart = %d, want 123456", got)
	}
	// The read populated memory again.
	sessionContextTokens.Lock()
	_, inMem := sessionContextTokens.m[sid]
	sessionContextTokens.Unlock()
	if !inMem {
		t.Fatal("fallback read must repopulate memory")
	}

	// reset also persists the post-compaction count.
	resetSessionContextTokens(sid, 4321)
	sessionContextTokens.Lock()
	delete(sessionContextTokens.m, sid)
	sessionContextTokens.Unlock()
	if got := sessionContextUsed(sid); got != 4321 {
		t.Fatalf("sessionContextUsed after reset+restart = %d, want 4321", got)
	}
}

// Path-traversal session ids are never read from or written to disk.
func TestContextTokensPersistenceRejectsUnsafeSessionID(t *testing.T) {
	const unsafe = "../escape"
	oldStore := sessionStore
	sessionStore = sessions.New(t.TempDir())
	t.Cleanup(func() { sessionStore = oldStore })
	clearCompactionState(unsafe)
	t.Cleanup(func() { clearCompactionState(unsafe) })

	setSessionContextTokens(unsafe, 999)
	if got := sessionContextUsed(unsafe); got != 999 {
		t.Fatalf("in-memory value = %d, want 999", got)
	}
	if path := contextTokensPath(unsafe); path != "" {
		t.Fatalf("unsafe session id must not map to a path: %q", path)
	}
}

// Without a sessionStore, persistence is a silent no-op.
func TestContextTokensPersistenceNoStoreIsNoop(t *testing.T) {
	const sid = "sess-no-store"
	oldStore := sessionStore
	sessionStore = nil
	t.Cleanup(func() { sessionStore = oldStore })
	clearCompactionState(sid)
	t.Cleanup(func() { clearCompactionState(sid) })

	setSessionContextTokens(sid, 777)
	if got := sessionContextUsed(sid); got != 777 {
		t.Fatalf("in-memory value = %d, want 777", got)
	}
	sessionContextTokens.Lock()
	delete(sessionContextTokens.m, sid)
	sessionContextTokens.Unlock()
	if got := sessionContextUsed(sid); got != 0 {
		t.Fatalf("without a store nothing is persisted, got %d", got)
	}
}

func TestSessionContextTokensPruning(t *testing.T) {
	oldStore := sessionStore
	sessionStore = nil
	t.Cleanup(func() { sessionStore = oldStore })
	now := time.Now()

	sessionContextTokens.Lock()
	sessionContextTokens.m = map[string]sessionContextEntry{
		"stale": {Tokens: 1, UpdatedAt: now.Add(-sessionContextTTL - time.Minute)},
		"fresh": {Tokens: 2, UpdatedAt: now.Add(-time.Minute)},
	}
	sessionContextTokens.Unlock()

	setSessionContextTokens("newer", 3)
	sessionContextTokens.Lock()
	_, stale := sessionContextTokens.m["stale"]
	_, fresh := sessionContextTokens.m["fresh"]
	sessionContextTokens.Unlock()
	if stale {
		t.Fatal("entry older than TTL must be pruned")
	}
	if !fresh {
		t.Fatal("fresh entry must be kept")
	}

	// Exceeding the cap drops the oldest entries.
	sessionContextTokens.Lock()
	sessionContextTokens.m = make(map[string]sessionContextEntry, maxSessionContextEntries+100)
	base := now.Add(-time.Hour)
	for i := 0; i < maxSessionContextEntries+100; i++ {
		id := "sess-" + strconv.Itoa(i)
		sessionContextTokens.m[id] = sessionContextEntry{Tokens: i, UpdatedAt: base.Add(time.Duration(i) * time.Second)}
	}
	sessionContextTokens.Unlock()
	setSessionContextTokens("newest", 42)

	sessionContextTokens.Lock()
	size := len(sessionContextTokens.m)
	_, oldest := sessionContextTokens.m["sess-0"]
	_, newest := sessionContextTokens.m["newest"]
	sessionContextTokens.Unlock()
	if size > maxSessionContextEntries {
		t.Fatalf("map size = %d, want <= %d", size, maxSessionContextEntries)
	}
	if oldest {
		t.Fatal("oldest entry must be pruned once over the cap")
	}
	if !newest {
		t.Fatal("newest entry must be kept")
	}
}

func TestCompactFailsPruning(t *testing.T) {
	compactMu.Lock()
	defer compactMu.Unlock()
	saved := compactFails
	compactFails = map[string]time.Time{}
	t.Cleanup(func() { compactFails = saved })
	now := time.Now()

	compactFails["stale"] = now.Add(-sessionContextTTL - time.Minute)
	for i := 0; i < maxSessionContextEntries+50; i++ {
		compactFails["fail-"+strconv.Itoa(i)] = now.Add(-time.Hour + time.Duration(i)*time.Second)
	}
	compactFails["recent"] = now
	pruneCompactFailsLocked(now)
	if _, ok := compactFails["stale"]; ok {
		t.Fatal("stale compactFails entry must be pruned")
	}
	if len(compactFails) > maxSessionContextEntries {
		t.Fatalf("compactFails size = %d, want <= %d", len(compactFails), maxSessionContextEntries)
	}
	if _, ok := compactFails["recent"]; !ok {
		t.Fatal("recent compactFails entry must be kept")
	}
	if _, ok := compactFails["fail-0"]; ok {
		t.Fatal("oldest compactFails entry must be pruned once over the cap")
	}
}

func writeTranscript(t *testing.T, configDir, project, sid string, lines ...string) string {
	t.Helper()
	path := filepath.Join(configDir, "projects", project, sid+".jsonl")
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestTranscriptContextTokens(t *testing.T) {
	const (
		big      = `{"type":"assistant","isSidechain":false,"message":{"usage":{"input_tokens":10,"cache_read_input_tokens":900,"cache_creation_input_tokens":90,"output_tokens":7}}}`
		small    = `{"type":"assistant","isSidechain":false,"message":{"usage":{"input_tokens":300}}}`
		side     = `{"type":"assistant","isSidechain":true,"message":{"usage":{"input_tokens":5}}}`
		apiError = `{"type":"assistant","isSidechain":false,"message":{"model":"<synthetic>","usage":{"input_tokens":0}}}`
		boundary = `{"type":"system","subtype":"compact_boundary","isSidechain":false,"compactMetadata":{"trigger":"manual","preTokens":1000,"postTokens":200}}`
		quoting  = `{"type":"user","message":{"content":"\"assistant\" \"compact_boundary\""}}`
	)
	long := `{"type":"user","message":{"content":"` + strings.Repeat("x", 500) + `"}}`
	old := transcriptTailBytes
	transcriptTailBytes = 64
	t.Cleanup(func() { transcriptTailBytes = old })
	for name, tc := range map[string]struct {
		lines []string
		want  int
	}{
		"latest assistant":          {[]string{small, big}, 1000},
		"sub-agent and errors":      {[]string{big, side, apiError, quoting}, 1000},
		"behind long tool results":  {[]string{small, big, long, long}, 1000},
		"compacted since":           {[]string{big, boundary, long}, 200},
		"answered after compaction": {[]string{big, boundary, small}, 300},
		"half-written last line":    {[]string{big, `{"type":"assistant","mess`}, 1000},
		"nothing usable":            {[]string{long, quoting}, 0},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			writeTranscript(t, dir, "-work", "sess-t", tc.lines...)
			if got := transcriptContextTokens("sess-t", map[string]string{"CLAUDE_CONFIG_DIR": dir}); got != tc.want {
				t.Fatalf("context tokens = %d, want %d", got, tc.want)
			}
		})
	}
	t.Run("newest of several, from the relay's own environment", func(t *testing.T) {
		dir := t.TempDir()
		t.Setenv("CLAUDE_CONFIG_DIR", dir)
		stale := writeTranscript(t, dir, "-a", "sess-t", big)
		writeTranscript(t, dir, "-b", "sess-t", small)
		past := time.Now().Add(-time.Hour)
		if err := os.Chtimes(stale, past, past); err != nil {
			t.Fatal(err)
		}
		if got := transcriptContextTokens("sess-t", nil); got != 300 {
			t.Fatalf("context tokens = %d, want 300", got)
		}
		if got := transcriptContextTokens("sess-none", nil); got != 0 {
			t.Fatalf("unknown session = %d, want 0", got)
		}
	})
}

// A personal assistant's turn starts a new relay that has only the restored
// transcript. It still compacts first, under the turn's own limits.
func TestManagedAssistantCompactsFromRestoredTranscript(t *testing.T) {
	const sid = "sess-managed"
	const settings = `{"disableAllHooks":true}`
	config := t.TempDir()
	t.Setenv("CLAUDE_CONFIG_DIR", config)
	writeTranscript(t, config, "-work", sid, `{"type":"assistant","isSidechain":false,"message":{"usage":{"input_tokens":1500}}}`)
	for name, managed := range map[string]bool{"managed": true, "ordinary": false} {
		t.Run(name, func(t *testing.T) {
			clearCompactionState(sid)
			t.Cleanup(func() { clearCompactionState(sid) })
			dir := installRecordingClaude(t, `case " $* " in
*" /compact "*) echo '{"type":"result","subtype":"success","result":"Compacted"}'; exit 0 ;;
esac
`+replyOK)
			body := postChatRequest(t, "hi", map[string]any{
				"stream": true, "session_id": sid, "max_context_tokens": 1000,
				"managed_assistant": managed, "settings": settings,
			})
			if !strings.Contains(body, "正在压缩上下文") {
				t.Fatalf("compaction notice missing:\n%s", body)
			}
			launches := recordedLaunches(t, dir)
			if len(launches) != 2 || !hasArg(launches[0], "/compact") {
				t.Fatalf("want compaction then turn: %q", launches)
			}
			compact, turn := launches[0], launches[1]
			if hasArg(compact, "--strict-mcp-config") != managed {
				t.Fatalf("compaction args = %q", compact)
			}
			for _, flag := range []string{"--setting-sources", "--settings", "--disallowedTools"} {
				if !managed {
					if hasArg(compact, flag) {
						t.Fatalf("ordinary compaction got %s: %q", flag, compact)
					}
				} else if got, want := flagValue(compact, flag), flagValue(turn, flag); !hasArg(compact, flag) || got != want {
					t.Fatalf("%s = %q, want %q", flag, got, want)
				}
			}
		})
	}
}
