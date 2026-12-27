package main

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/proc"
)

// setLiveTiming changes one of the live timing vars for the test. Call it
// before newLiveEnv, so that the env's cleanup still ends its processes with
// the short values.
func setLiveTiming(t *testing.T, v *time.Duration, d time.Duration) {
	t.Helper()
	old := *v
	*v = d
	t.Cleanup(func() { *v = old })
}

// installLiveCLI puts source in front of the claude on PATH.
func installLiveCLI(t *testing.T, source string) {
	t.Helper()
	bin := t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "claude"), []byte(source), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
}

// compactLiveClaude is fakeLiveClaude writing its JSON the way the real CLI
// does, without spaces: such lines take the shortcuts for stream events.
func compactLiveClaude(t *testing.T) string {
	t.Helper()
	const spaced, compact = `json.dumps(o) + "\n"`, `json.dumps(o, separators=(",", ":")) + "\n"`
	if strings.Count(fakeLiveClaude, spaced) != 1 {
		t.Fatal("fakeLiveClaude writes its output differently now")
	}
	return strings.Replace(fakeLiveClaude, spaced, compact, 1)
}

// wrapLiveClaude makes claude a shell script; "$CLI" in it is the fake.
func wrapLiveClaude(t *testing.T, script string) {
	t.Helper()
	cli := filepath.Join(t.TempDir(), "cli.py")
	if err := os.WriteFile(cli, []byte(compactLiveClaude(t)), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CLI", cli)
	installLiveCLI(t, "#!/bin/sh\n"+script)
}

// loggedRuns notes when each process starts and is gone. While $FAKE_DIR/hold
// exists a process that is done stays around, like one whose command does not
// let go.
const loggedRuns = `echo "start $*" >> "$FAKE_DIR/runs"
"$CLI" "$@"
while [ -e "$FAKE_DIR/hold" ]; do sleep 0.02; done
echo "end $*" >> "$FAKE_DIR/runs"
`

// liveRuns is the start/end sequence of a session's processes.
func liveRuns(e *liveEnv, sessionID string) string {
	data, _ := os.ReadFile(filepath.Join(e.dir, "runs"))
	var out []string
	for _, line := range strings.Split(string(data), "\n") {
		if what, args, _ := strings.Cut(line, " "); strings.Contains(args+" ", " "+sessionID+" ") {
			out = append(out, what)
		}
	}
	return strings.Join(out, " ")
}

// liveRequests counts the requests that reached and left the driver's handlers.
type liveRequests struct{ entered, left atomic.Int64 }

func countLiveRequests(e *liveEnv) *liveRequests {
	n, inner := &liveRequests{}, e.srv.Config.Handler
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n.entered.Add(1)
		defer n.left.Add(1)
		inner.ServeHTTP(w, r)
	}))
	e.t.Cleanup(srv.Close)
	e.srv = srv
	return n
}

// chatInBackground sends a chat request that may have to wait its turn; its
// whole response arrives on the channel.
func chatInBackground(e *liveEnv, body []byte) <-chan string {
	ctx, cancel := context.WithCancel(context.Background())
	e.t.Cleanup(cancel)
	out := make(chan string, 1)
	url := e.srv.URL + "/v1/chat/completions"
	go func() {
		req, _ := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			out <- "request failed: " + err.Error()
			return
		}
		defer resp.Body.Close()
		data, _ := io.ReadAll(resp.Body)
		out <- string(data)
	}()
	return out
}

func waitChat(t *testing.T, chat <-chan string) string {
	t.Helper()
	select {
	case body := <-chat:
		return body
	case <-time.After(5 * time.Second):
		t.Fatal("a request was still held up after 5s")
		return ""
	}
}

func closeLive(e *liveEnv, sessionID string) {
	e.t.Helper()
	resp := e.post(context.Background(), "/live/close", []byte(fmt.Sprintf(`{"session_id":%q,"reason":"user"}`, sessionID)))
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		e.t.Fatalf("close status %d", resp.StatusCode)
	}
}

func releaseHold(e *liveEnv) { os.Remove(filepath.Join(e.dir, "hold")) }

// Two processes on one session overwrite each other's record of it, so its
// second request waits for the first one's process. Other sessions do not.
func TestRequestsOfOneSessionNeverRunTogether(t *testing.T) {
	e := newLiveEnv(t)
	requests := countLiveRequests(e)
	wrapLiveClaude(t, loggedRuns)
	first := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-same", "u1", "busy", deadlineIn(time.Hour), nil))
	first.until("reply:Human: busy", 5*time.Second)
	second := chatInBackground(e, chatBody("sess-same", "u1", "second", deadlineIn(time.Hour), nil))
	waitFor(t, "the second request", func() bool { return requests.entered.Load() == 2 })

	// By the time this one is through, the second would have started as well.
	other := chatInBackground(e, chatBody("sess-other", "u1", "hello", deadlineIn(time.Hour), nil))
	if body := waitChat(t, other); !strings.Contains(body, "reply:Human: hello") {
		t.Fatalf("another session:\n%s", body)
	}
	if got := liveRuns(e, "sess-same"); got != "start" {
		t.Fatalf("processes of the session while its first turn runs: %s", got)
	}

	e.touch("go")
	first.rest(5 * time.Second)
	if body := waitChat(t, second); !strings.Contains(body, "reply:Human: second") {
		t.Fatalf("second request:\n%s", body)
	}
	if got := liveRuns(e, "sess-same"); got != "start end start end" {
		t.Fatalf("processes of the session: %s", got)
	}
}

// A message right after the background phase was closed waits for the old
// process: starting beside it would put two processes on the session.
func TestNewTurnWaitsForTheEndingProcess(t *testing.T) {
	e := newLiveEnv(t)
	t.Cleanup(func() { releaseHold(e) })
	requests := countLiveRequests(e)
	wrapLiveClaude(t, loggedRuns)
	e.startLiveSession("sess-ending", deadlineIn(time.Hour))
	e.touch("hold")
	closeLive(e, "sess-ending")
	before := requests.entered.Load()
	next := chatInBackground(e, chatBody("sess-ending", "u1", "fresh", deadlineIn(time.Hour), nil))
	waitFor(t, "the new request", func() bool { return requests.entered.Load() == before+1 })

	// By the time this one answers, the new turn would have started as well.
	other := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-other", "u1", "hello", deadlineIn(time.Hour), nil))
	other.until("reply:Human: hello", 5*time.Second)
	if got := liveRuns(e, "sess-ending"); got != "start" {
		t.Fatalf("processes of the session while the old one is still there: %s", got)
	}

	releaseHold(e)
	if body := waitChat(t, next); !strings.Contains(body, "reply:Human: fresh") {
		t.Fatalf("new turn:\n%s", body)
	}
	if got := liveRuns(e, "sess-ending"); got != "start end start end" {
		t.Fatalf("processes of the session: %s", got)
	}
}

// An old process that never leaves is killed after liveEndWait, and the new
// turn is answered.
func TestNewTurnKillsAnEndingProcessThatStays(t *testing.T) {
	setLiveTiming(t, &liveEndWait, 200*time.Millisecond)
	e := newLiveEnv(t)
	t.Cleanup(func() { releaseHold(e) })
	wrapLiveClaude(t, loggedRuns)
	e.startLiveSession("sess-stuck", deadlineIn(time.Hour))
	old := lookupLive("sess-stuck")
	e.touch("hold")
	closeLive(e, "sess-stuck")

	asked := time.Now()
	next := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-stuck", "u1", "fresh", deadlineIn(time.Hour), nil))
	next.until("reply:Human: fresh", 3*time.Second)
	if took := time.Since(asked); took > 5*time.Second {
		t.Fatalf("the new turn was held up for %s", took)
	}
	if !old.isEnded() {
		t.Fatal("the old process is still there beside the new one")
	}
	if got := liveRuns(e, "sess-stuck"); got != "start start" {
		t.Fatalf("processes of the session: %s, want the first one killed", got)
	}
	releaseHold(e)
	next.rest(5 * time.Second)
}

// scriptedClaude says what the test appends to $FAKE_DIR/say and takes no
// notice of its stdin: neither closing it nor an interrupt makes it leave. The
// time limit is for a test that could not get rid of it.
const scriptedClaude = `#!/usr/bin/env python3
import os, sys, time
give_up = time.time() + 20
with open(os.path.join(os.environ["FAKE_DIR"], "say")) as said:
    while time.time() < give_up:
        line = said.readline()
        if line:
            sys.stdout.write(line)
            sys.stdout.flush()
        else:
            time.sleep(0.01)
`

const (
	saidInit   = `{"type":"system","subtype":"init"}`
	saidText   = `{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"on it"}}}`
	saidResult = `{"type":"result","subtype":"success","is_error":false,"result":"","usage":{"input_tokens":1,"output_tokens":1}}`
)

func saidTaskStarted(id string) string {
	return fmt.Sprintf(`{"type":"system","subtype":"task_started","task_id":%q,"description":"task %s","task_type":"local_bash","is_backgrounded":true}`, id, id)
}

func saidTaskStatus(id, status string) string {
	return fmt.Sprintf(`{"type":"system","subtype":"task_updated","task_id":%q,"patch":{"status":%q}}`, id, status)
}

// newScriptedEnv is a liveEnv whose CLI is scriptedClaude. Only a kill ends
// it, so the grace is short.
func newScriptedEnv(t *testing.T) *liveEnv {
	t.Helper()
	setLiveTiming(t, &liveKillGrace, 300*time.Millisecond)
	setLiveTiming(t, &liveInterruptGrace, 300*time.Millisecond)
	e := newLiveEnv(t)
	// The installed claude is a wrapper around the real program: killing only
	// the wrapper would leave the program running.
	cli := filepath.Join(t.TempDir(), "cli.py")
	if err := os.WriteFile(cli, []byte(scriptedClaude), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CLI", cli)
	installLiveCLI(t, "#!/bin/sh\n\"$CLI\" \"$@\"\nexit $?\n")
	e.touch("say")
	return e
}

func sayLive(e *liveEnv, lines ...string) {
	e.t.Helper()
	f, err := os.OpenFile(filepath.Join(e.dir, "say"), os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		e.t.Fatal(err)
	}
	defer f.Close()
	if _, err := f.WriteString(strings.Join(lines, "\n") + "\n"); err != nil {
		e.t.Fatal(err)
	}
}

// startScriptedSession brings the session into its background phase with t1
// and t2 running.
func startScriptedSession(e *liveEnv, sessionID string, deadline int64) {
	e.t.Helper()
	sayLive(e, saidInit, saidText, saidTaskStarted("t1"), saidTaskStarted("t2"), saidResult)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody(sessionID, "u1", "work", deadline, nil))
	if body := chat.rest(5 * time.Second); lookupLive(sessionID) == nil {
		e.t.Fatalf("not in the background phase:\n%s", body)
	}
}

// A process that ignores a closed stdin or an interrupt is killed after the
// grace: otherwise it keeps the session and the node's memory, and the
// platform shows the phase as ending for good.
func TestProcessThatIgnoresTheEndIsKilled(t *testing.T) {
	for _, tc := range []struct {
		name     string
		deadline time.Duration
		end      func(e *liveEnv, sid string)
		state    string
	}{
		{"closed by the user", time.Hour, closeLive, "stopped"},
		{"deadline", time.Second, func(*liveEnv, string) {}, "expired"},
		{"turn stopped", time.Hour, func(e *liveEnv, sid string) {
			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			chat := e.stream(ctx, "/v1/chat/completions", chatBody(sid, "u1", "one more", deadlineIn(time.Hour), nil))
			chat.until(`"live_joined"`, 5*time.Second)
		}, "stopped"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newScriptedEnv(t)
			startScriptedSession(e, "sess-deaf", deadlineIn(tc.deadline))
			pid := lookupLive("sess-deaf").p.cmd.Process.Pid
			attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-deaf"}`))
			tc.end(e, "sess-deaf")
			if end := attach.rest(5 * time.Second); !strings.Contains(end, `"background_end":{"state":"`+tc.state+`"`) {
				t.Fatalf("attach end:\n%s", end)
			}
			if err := syscall.Kill(pid, 0); err != syscall.ESRCH {
				t.Fatalf("process %d is still there: %v", pid, err)
			}
		})
	}
}

// The process dies while it answers a message of its background phase: the
// asker is told at once, and the session takes the next message.
func TestCrashDuringAJoinedTurnFailsIt(t *testing.T) {
	e := newLiveEnv(t)
	wrapLiveClaude(t, `exec "$CLI" "$@"`)
	e.startLiveSession("sess-died", deadlineIn(time.Hour))
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-died"}`))
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-died", "u1", "hang on", deadlineIn(time.Hour), nil))
	chat.until("reply:Human: hang on", 5*time.Second)
	proc.KillGroup(lookupLive("sess-died").p.cmd)

	body := chat.rest(3 * time.Second)
	if !strings.Contains(body, "incomplete_result") || !strings.Contains(body, `"x_relay_error":true`) || !strings.HasSuffix(body, "data: [DONE]") {
		t.Fatalf("the asker was not told:\n%s", body)
	}
	if end := attach.rest(3 * time.Second); !strings.Contains(end, `"background_end":{"state":"failed"`) {
		t.Fatalf("attach end:\n%s", end)
	}
	next := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-died", "u1", "again", deadlineIn(time.Hour), nil))
	if body := next.rest(5 * time.Second); !strings.Contains(body, "reply:Human: again") {
		t.Fatalf("next message:\n%s", body)
	}
}
