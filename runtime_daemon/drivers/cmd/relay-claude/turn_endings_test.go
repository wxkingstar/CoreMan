package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/sessions"
)

// askOrFreezeSteps adds two behaviours to fakeLiveClaude. While a file "ask"
// exists, its next turn asks the user a question and, unless it is interrupted,
// goes on by itself after a while and leaves a file "went_on". A message
// containing "freeze" makes it start a command and ignore every request to stop
// while it keeps talking.
const askOrFreezeSteps = `    text("reply:" + t)
    if "freeze" in t:
        import signal, subprocess
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        command = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        open(os.path.join(D, "command_bg" if "spawn" in t else "command"), "w").write(str(command.pid))
        open(os.path.join(D, "frozen"), "a").write("%d\n" % os.getpid())
        for _ in range(1200):
            text(".")
            time.sleep(0.05)
        os._exit(0)
    if os.path.exists(os.path.join(D, "ask")):
        os.remove(os.path.join(D, "ask"))
        open(os.path.join(D, "pid"), "w").write(str(os.getpid()))
        questions = {"questions": [{"question": "Which color?"}]}
        for ev in ({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "q1", "name": "AskUserQuestion"}},
                   {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps(questions)}},
                   {"type": "content_block_stop", "index": 1}):
            out({"type": "stream_event", "event": ev})
        out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": questions}]}})
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                l = q.get(timeout=0.02)
            except queue.Empty:
                continue
            if l is None:
                eof[0] = True
                continue
            m = json.loads(l)
            if m["type"] == "control_request" and m["request"]["subtype"] == "interrupt":
                interrupt(m)
                return
        open(os.path.join(D, "went_on"), "w").close()
`

func newAskingEnv(t *testing.T) *liveEnv {
	t.Helper()
	e := newLiveEnv(t)
	script := strings.Replace(fakeLiveClaude, "    text(\"reply:\" + t)\n", askOrFreezeSteps, 1)
	path, err := exec.LookPath("claude")
	if err != nil || script == fakeLiveClaude {
		t.Fatalf("cannot script the fake claude at %q: %v", path, err)
	}
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return e
}

// stoppedAtTheQuestion fails when claude went on without the user's answer.
func (e *liveEnv) stoppedAtTheQuestion() {
	e.t.Helper()
	waitProcessGone(e.t, filepath.Join(e.dir, "pid"))
	if _, err := os.Stat(filepath.Join(e.dir, "went_on")); err == nil {
		e.t.Fatal("claude went on without waiting for the answer")
	}
}

func requireOneQuestion(t *testing.T, body string) {
	t.Helper()
	if !strings.Contains(body, `"name":"AskUserQuestion"`) || !strings.Contains(body, "Which color?") {
		t.Fatalf("the question did not reach the stream:\n%s", body)
	}
	if n := strings.Count(body, "data: [DONE]"); n != 1 {
		t.Fatalf("stream ended %d time(s), want once:\n%s", n, body)
	}
}

// The user has to answer first: claude is stopped at its question, whether or
// not background tasks run beside the turn or the caller brings its own tools.
func TestQuestionStopsClaude(t *testing.T) {
	callerTools := map[string]any{"tools": []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup", "parameters": map[string]any{}}}}}
	for name, turn := range map[string]struct {
		text  string
		extra map[string]any
	}{"plain": {"hello", nil}, "with background tasks": {"spawn work", nil}, "with the caller's tools": {"hello", callerTools}} {
		t.Run(name, func(t *testing.T) {
			e := newAskingEnv(t)
			e.touch("ask")
			chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-ask", "u1", turn.text, deadlineIn(time.Hour), turn.extra))
			requireOneQuestion(t, chat.rest(5*time.Second))
			e.stoppedAtTheQuestion()
		})
	}
}

// The same for a message answered inside a process that is in its background
// phase.
func TestQuestionInAJoinedTurnStopsClaude(t *testing.T) {
	e := newAskingEnv(t)
	e.startLiveSession("sess-ask-joined", deadlineIn(time.Hour))
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-ask-joined"}`))
	attach.until(`"background_tasks"`, 2*time.Second)
	e.touch("ask")
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-ask-joined", "u1", "pick one", deadlineIn(time.Hour), nil))
	requireOneQuestion(t, chat.rest(5*time.Second))
	if end := attach.rest(5 * time.Second); !strings.Contains(end, `"background_end":{"state":"stopped"`) {
		t.Fatalf("attach end:\n%s", end)
	}
	e.stoppedAtTheQuestion()
}

// A turn claude continues on its own has no chat request that could leave, so
// only the relay stops it. The watcher gets the question and then the end of
// the phase; the question itself does not end its stream.
func TestQuestionInAContinuedTurnStopsClaude(t *testing.T) {
	e := newAskingEnv(t)
	e.startLiveSession("sess-ask-bg", deadlineIn(time.Hour))
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-ask-bg"}`))
	attach.until(`"background_tasks"`, 2*time.Second)
	e.touch("ask")
	e.touch("complete_t1")
	body := attach.rest(5 * time.Second)
	requireOneQuestion(t, body)
	asked, ended, done := strings.Index(body, "AskUserQuestion"), strings.Index(body, `"background_end":{"state":"stopped"`), strings.Index(body, "data: [DONE]")
	if ended < asked || done < ended {
		t.Fatalf("question at %d, end of the phase at %d, [DONE] at %d:\n%s", asked, ended, done, body)
	}
	e.stoppedAtTheQuestion()
}

// A claude that ignores the stop, gives no result and does not exit is killed
// with the command it runs, and only then the session's next message gets its turn. The relay waits 10s
// for the result and, with background tasks, 5s more; both waits are fixed, so
// the two cases run side by side and take about 15s.
func TestStuckClaudeIsKilledAfterAStop(t *testing.T) {
	e := newAskingEnv(t)
	old := abortExitGrace
	abortExitGrace = 200 * time.Millisecond
	t.Cleanup(func() { abortExitGrace = old })
	frozen := func() (pids []int) {
		data, _ := os.ReadFile(filepath.Join(e.dir, "frozen"))
		for _, line := range strings.Fields(string(data)) {
			pid, _ := strconv.Atoi(line)
			pids = append(pids, pid)
		}
		return pids
	}
	// Runs before the server closes, which waits for the turns.
	t.Cleanup(func() {
		if t.Failed() {
			for _, pid := range frozen() {
				_ = syscall.Kill(-pid, syscall.SIGKILL)
			}
		}
	})

	stuck := []struct{ sid, text, command string }{{"sess-stuck", "freeze", "command"}, {"sess-stuck-bg", "spawn freeze", "command_bg"}}
	for i, turn := range stuck {
		ctx, stop := context.WithCancel(context.Background())
		defer stop()
		chat := e.stream(ctx, "/v1/chat/completions", chatBody(turn.sid, "u1", turn.text, deadlineIn(time.Hour), nil))
		chat.until("reply:", 5*time.Second)
		waitFor(t, "claude to freeze", func() bool { return len(frozen()) == i+1 })
		stop()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	for i, turn := range stuck {
		next := e.stream(ctx, "/v1/chat/completions", chatBody(turn.sid, "u1", "again", deadlineIn(time.Hour), nil))
		if syscall.Kill(frozen()[i], 0) == nil {
			t.Fatalf("%s: the next turn started beside the stuck claude", turn.sid)
		}
		waitProcessGone(t, filepath.Join(e.dir, turn.command))
		if body := next.rest(5 * time.Second); !strings.Contains(body, "reply:Human: again") {
			t.Fatalf("%s: next turn:\n%s", turn.sid, body)
		}
	}
}

type streamTurnHandler func(w http.ResponseWriter, r *http.Request, args []string, prompt, chatID string, created int64, model string, includeUsage bool, workingDir string, envVars map[string]string, sessionID string, maxContextTokens int)

var streamTurnHandlers = map[string]streamTurnHandler{"stream": handleStreamResponse, "stream with tools": handleBufferedStreamResponse}

// openFakeTurn starts one streamed turn of the fake claude on PATH.
func openFakeTurn(t *testing.T, handler streamTurnHandler, env map[string]string) *sseStream {
	t.Helper()
	sessionStore = sessions.New(t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handler(w, r, []string{"--model", "m"}, "hi", "chat-end", 1, "m", true, "", env, "", 0)
	}))
	t.Cleanup(srv.Close)
	return (&liveEnv{t: t, srv: srv}).stream(context.Background(), "/", nil)
}

// The daemon and the platform cut a stream that is silent for 120s, which
// stops the turn: a command without output needs keepalives too.
func TestQuietCommandKeepsTheStreamAlive(t *testing.T) {
	old := heartbeatInterval
	heartbeatInterval = 30 * time.Millisecond
	t.Cleanup(func() { heartbeatInterval = old })
	for name, handler := range streamTurnHandlers {
		t.Run(name, func(t *testing.T) {
			writeFakeClaude(t, `echo "$WORKING"
i=0
while [ ! -e "$GO" ] && [ $i -lt 80 ]; do sleep 0.05; i=$((i+1)); done
[ -e "$GO" ] || { echo '{"type":"result","is_error":true,"result":"no keepalive in time"}'; exit; }
echo '{"type":"result","subtype":"success","result":"working"}'`)
			finish := filepath.Join(t.TempDir(), "go")
			turn := openFakeTurn(t, handler, map[string]string{"WORKING": workingLine, "GO": finish})
			turn.until(`"working"`, 5*time.Second)
			turn.until(": keepalive", 5*time.Second)
			if err := os.WriteFile(finish, nil, 0o600); err != nil {
				t.Fatal(err)
			}
			end := turn.rest(5 * time.Second)
			if !strings.Contains(end, `"finish_reason":"stop"`) || !strings.HasSuffix(end, "data: [DONE]") || strings.Contains(end, "x_relay_error") {
				t.Fatalf("end of a normal turn:\n%s", end)
			}
		})
	}
}

// A claude that dies halfway leaves the answer so far, the reason and a closed
// stream.
func TestCrashMidAnswerReportsAnIncompleteResult(t *testing.T) {
	writeFakeClaude(t, `echo "$WORKING"
exit 1`)
	for name, handler := range streamTurnHandlers {
		t.Run(name, func(t *testing.T) {
			body := openFakeTurn(t, handler, map[string]string{"WORKING": workingLine}).rest(5 * time.Second)
			answer, reason := strings.Index(body, `"working"`), strings.Index(body, "incomplete_result")
			if answer < 0 || reason < answer || !strings.Contains(body[reason:], `"x_relay_error":true`) || !strings.Contains(body[reason:], `"finish_reason":"stop"`) || !strings.HasSuffix(body, "data: [DONE]") {
				t.Fatalf("crashed turn:\n%s", body)
			}
		})
	}
}

// runHealthProbe sends the node's health check request to the fake claude.
func runHealthProbe(t *testing.T, script string) (status int, reply map[string]any, raw string) {
	t.Helper()
	writeFakeClaude(t, "/bin/cat >/dev/null\n"+script)
	sessionStore = sessions.New(t.TempDir())
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
		`{"stream":false,"session_id":"","max_turns":1,"permission_mode":"plan","messages":[{"role":"user","content":"Reply OK."}]}`)))
	if err := json.Unmarshal(rec.Body.Bytes(), &reply); err != nil {
		t.Fatalf("status %d, body is not JSON: %s", rec.Code, rec.Body.String())
	}
	return rec.Code, reply, rec.Body.String()
}

// The node tells "sign in again" or "switch the account" from "down" by this
// text only (AUTH_FAILURE_MARKERS in runtime_daemon/daemon.py); the rest of
// stderr may carry the prompt and stays out.
func TestFailedProbeCarriesTheReason(t *testing.T) {
	for stderr, want := range map[string]string{
		"Your Claude session has expired. Sign in again.":      "session_expired: Claude login session has expired",
		"OAuth session expired":                                "session_expired: Claude login session has expired",
		"This account is on hold.":                             "account_on_hold: Claude account is on hold",
		"API Error: 403 account_on_hold":                       "account_on_hold: Claude account is on hold",
		"Not logged in - Please run /login":                    "authentication_error: Claude authentication failed",
		"Failed to authenticate. API Error: invalid x-api-key": "authentication_error: Claude authentication failed",
	} {
		t.Run(stderr, func(t *testing.T) {
			status, reply, raw := runHealthProbe(t, "echo '"+stderr+"' >&2\necho 'private-user-prompt' >&2\nexit 1")
			detail, _ := reply["error"].(map[string]any)
			if status != http.StatusInternalServerError || detail["message"] != want+": Claude process failed (exit code 1)" {
				t.Fatalf("status %d: %s", status, raw)
			}
		})
	}
}

// Without text there is no answer: the check must not count it as one.
func TestEmptyReplyFailsTheProbe(t *testing.T) {
	status, _, raw := runHealthProbe(t, `echo '{"type":"result","subtype":"success","result":""}'`)
	if status != http.StatusInternalServerError || !strings.Contains(raw, "Empty response from Claude") {
		t.Fatalf("status %d: %s", status, raw)
	}
}

func TestProbeReplyNamesTheModelInUse(t *testing.T) {
	status, reply, raw := runHealthProbe(t, `echo '{"type":"assistant","message":{"model":"claude-observed","content":[{"type":"text","text":"OK"}]}}'
echo '{"type":"assistant","parent_tool_use_id":"toolu_1","message":{"model":"claude-child","content":[]}}'
echo '{"type":"result","subtype":"success","result":"OK"}'`)
	if status != http.StatusOK || reply["x_actual_model"] != "claude-observed" || reply["model"] != defaultModel || !strings.Contains(raw, `"content":"OK"`) {
		t.Fatalf("status %d: %s", status, raw)
	}
}

// An ended background phase is kept for a late watcher only for a while.
func TestEndedLiveSessionIsForgotten(t *testing.T) {
	old := liveTombstoneTTL
	liveTombstoneTTL = 100 * time.Millisecond
	t.Cleanup(func() { liveTombstoneTTL = old })
	e := newLiveEnv(t)
	e.startLiveSession("sess-forget", deadlineIn(time.Hour))
	e.touch("crash")
	waitFor(t, "the ended session to go", func() bool { return lookupLive("sess-forget") == nil })
	resp := e.post(context.Background(), "/live/attach", []byte(`{"session_id":"sess-forget"}`))
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("attach after the entry expired: status %d", resp.StatusCode)
	}
}

// A new phase of the same session is not the one that expires.
func TestExpiryLeavesANewPhaseOfTheSessionAlone(t *testing.T) {
	old := liveTombstoneTTL
	liveTombstoneTTL = 50 * time.Millisecond
	put := func(id string) *liveSession {
		s := &liveSession{id: id, p: &claudeProc{tasks: newBGTracker(), exited: make(chan struct{})}, done: make(chan struct{})}
		close(s.p.exited)
		liveSessions.Lock()
		liveSessions.m[id] = s
		liveSessions.Unlock()
		return s
	}
	t.Cleanup(func() {
		liveTombstoneTTL = old
		if s := lookupLive("sess-expiry"); s != nil {
			dropLive(s)
		}
	})
	put("sess-expiry").finish()
	current := put("sess-expiry")
	// A phase that ends later expires later: once it is gone, the first timer
	// has fired.
	time.Sleep(20 * time.Millisecond)
	put("sess-expiry-later").finish()
	waitFor(t, "the later phase to expire", func() bool { return lookupLive("sess-expiry-later") == nil })
	if lookupLive("sess-expiry") != current {
		t.Fatal("the old phase's expiry removed the new one")
	}
}

// TestCleanupDriverProcess is the driver process of the test below.
func TestCleanupDriverProcess(t *testing.T) {
	dir := os.Getenv("COREMAN_CLEANUP_DRIVER_TEST")
	if dir == "" {
		return
	}
	flag.CommandLine = flag.NewFlagSet("relay-claude", flag.ExitOnError)
	os.Args = []string{"relay-claude", "-socket", filepath.Join(dir, "driver.sock"), "-sessions-dir", filepath.Join(dir, "sessions"), "-log-file", "-"}
	main()
}

// The cleanup runs hourly, too long to wait for: a running driver is asked for
// its goroutines (SIGQUIT) instead, and the cleanup loop must be among them.
func TestRunningDriverHasTheSessionCleanupLoop(t *testing.T) {
	dir, err := os.MkdirTemp("", "cm-clean-") // short: a Unix socket goes in
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	cmd := exec.Command(os.Args[0], "-test.run=^TestCleanupDriverProcess$")
	cmd.Env = append(os.Environ(), "COREMAN_CLEANUP_DRIVER_TEST="+dir, "GOTRACEBACK=all")
	var output bytes.Buffer
	cmd.Stdout, cmd.Stderr = &output, &output
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill() })
	waitFor(t, "the driver to listen", func() bool {
		conn, err := net.Dial("unix", filepath.Join(dir, "driver.sock"))
		if err != nil {
			return false
		}
		conn.Close()
		return true
	})
	if err := cmd.Process.Signal(syscall.SIGQUIT); err != nil {
		t.Fatal(err)
	}
	_ = cmd.Wait()
	if !strings.Contains(output.String(), "sessions.(*Store).StartCleanup") {
		t.Fatalf("no session cleanup in the running driver:\n%s", output.String())
	}
}
