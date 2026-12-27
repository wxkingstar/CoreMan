package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

const (
	// hangLimit bounds everything that should happen at once; what needs this
	// long hangs.
	hangLimit = 10 * time.Second
	// logPID starts a fake codex that notes its process.
	logPID = `echo $$ >> "$PIDLOG"
`
)

// pidLog collects the processes of a fake codex that begins with logPID.
func pidLog(t *testing.T) (pids func() []int) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "pids")
	t.Setenv("PIDLOG", path)
	return func() (pids []int) {
		data, _ := os.ReadFile(path)
		for _, line := range strings.Fields(string(data)) {
			pid, _ := strconv.Atoi(line)
			pids = append(pids, pid)
		}
		return pids
	}
}

// assertProcessesExited waits until none of the processes is left.
func assertProcessesExited(t *testing.T, pids []int) {
	t.Helper()
	if len(pids) == 0 {
		t.Fatal("no process was started")
	}
	end := time.Now().Add(hangLimit / 2)
	for _, pid := range pids {
		for syscall.Kill(pid, 0) != syscall.ESRCH {
			if time.Now().After(end) {
				_ = syscall.Kill(-pid, syscall.SIGKILL)
				t.Fatal("codex is still running")
			}
			time.Sleep(5 * time.Millisecond)
		}
	}
}

func waitUntilTrue(t *testing.T, what string, cond func() bool) {
	t.Helper()
	for end := time.Now().Add(hangLimit); !cond(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("never happened: " + what)
		}
	}
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// finishesInTime runs f, which must not end the test itself.
func finishesInTime(t *testing.T, f func()) {
	t.Helper()
	over := make(chan struct{})
	go func() { defer close(over); f() }()
	select {
	case <-over:
	case <-time.After(hangLimit):
		t.Fatal("it does not come to an end")
	}
}

// install replaces the bench's codex; processes log their pid.
func (b *warmBench) install(script string) (pids func() []int) {
	b.t.Helper()
	b.write(filepath.Join(b.dir, "codex"), "#!/bin/sh\n"+logPID+script)
	return pidLog(b.t)
}

// post sends session s one message through the HTTP handler.
func (b *warmBench) post(ctx context.Context, stream bool) *httptest.ResponseRecorder {
	body, _ := json.Marshal(map[string]any{
		"model": "codex/m", "stream": stream, "stream_options": map[string]bool{"include_usage": true},
		"session_id": "s", "working_dir": b.dir, "env_vars": personRequest("s", "ann", "T").EnvVars,
		"messages": []map[string]string{{"role": "user", "content": "hi"}},
	})
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(body)).WithContext(ctx))
	return rec
}

func assertNoRunLeft(t *testing.T) {
	t.Helper()
	appRunsMu.Lock()
	defer appRunsMu.Unlock()
	if len(appRuns) != 0 || len(appTurns) != 0 {
		t.Errorf("%d runs and %d turns left behind", len(appRuns), len(appTurns))
	}
}

// A broken installation or login ends codex before it answers anything. The
// stream is alive meanwhile, so only the driver can tell the user.
func TestCodexThatExitsDuringTheHandshakeIsReported(t *testing.T) {
	const fail = "echo 'authentication failed' >&2\nexit 1\n"
	for name, script := range map[string]string{
		"initialize": "IFS= read -r line\n" + fail,
		"thread/resume": `IFS= read -r line
echo '{"id":1,"result":{}}'
IFS= read -r line
IFS= read -r line
` + fail,
	} {
		for _, stream := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s stream=%v", name, stream), func(t *testing.T) {
				b := newWarmBench(t, "", "")
				pids := b.install(script)
				if err := threads.Set("s", "old-thread"); err != nil {
					t.Fatal(err)
				}
				var rec *httptest.ResponseRecorder
				finishesInTime(t, func() { rec = b.post(context.Background(), stream) })
				body := rec.Body.String()
				if !strings.Contains(body, "codex produced no output: ") {
					t.Fatal(body)
				}
				if stream {
					for _, want := range []string{"[codex error]", `"x_relay_error":true`, "data: [DONE]"} {
						if !strings.Contains(body, want) {
							t.Errorf("no %s in\n%s", want, body)
						}
					}
				} else if rec.Code != 500 {
					t.Errorf("code=%d", rec.Code)
				}
				if got := threads.Get("s"); got != "old-thread" {
					t.Errorf("the conversation was dropped: %q", got)
				}
				if n := len(pids()); n != 1 {
					t.Errorf("%d processes, want no second try", n)
				}
				assertNoRunLeft(t)
			})
		}
	}
}

// A codex that neither answers nor exits must at least be stoppable: until then
// the session's next message waits as well.
func TestStoppingDuringASilentHandshakeEndsCodex(t *testing.T) {
	b := newWarmBench(t, "", "")
	pids := b.install("while IFS= read -r line; do printf '%s\\n' \"$line\" >> \"$APPLOG\"; done\n")
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	over := make(chan struct{})
	go func() { defer close(over); b.post(ctx, true) }()
	waitUntilTrue(t, "codex is asked to initialize", func() bool { return fileExists(b.log) })
	stop()
	finishesInTime(t, func() { <-over })
	assertProcessesExited(t, pids())
	assertNoRunLeft(t)
}

// A process left behind keeps the thread's writer lock (the session's next
// message cannot resume it) and this turn's credentials.
func TestCodexThatIsNotKeptHasExited(t *testing.T) {
	done := answerOn("fresh-thread", "ok")
	for name, turn := range map[string]string{
		"failed turn":             turnBegun + `say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"no"}}}}'`,
		"work with a subagent":    turnBegun + usedSubagent + done,
		"command still running":   turnBegun + leftRunning + done,
		"subagent without a call": turnBegun + subagentSpoke + done,
		// The driver gives it five seconds before it kills it.
		"ignores its stdin": turnBegun + usedSubagent + done + "\nexec /bin/sleep 30",
	} {
		t.Run(name, func(t *testing.T) {
			b := newWarmBench(t, "", "")
			pids := b.install(appServerStub(reloaded, turn))
			finishesInTime(t, func() { b.post(context.Background(), true) })
			assertProcessesExited(t, pids())
		})
	}
	t.Run("stopped turn", func(t *testing.T) {
		b := newWarmBench(t, "", "")
		pids := b.install(appServerStub(reloaded, turnBegun))
		ctx, stop := context.WithCancel(context.Background())
		defer stop()
		over := make(chan struct{})
		go func() { defer close(over); b.post(ctx, true) }()
		waitTurn(t, "s")
		stop()
		finishesInTime(t, func() { <-over })
		assertProcessesExited(t, pids())
	})
}

// A command of the last turn still has its credentials: the process it runs
// in goes with it, by codex's own list of what is running.
func TestCodexWithABackgroundTerminalIsClosed(t *testing.T) {
	b := newWarmBench(t, "", "")
	pids := b.install(appServerStub(reloaded, answerOn("fresh-thread", "ok")))
	t.Setenv("TERMINALS", `{"processId":"1"}`)
	if body := b.post(context.Background(), true).Body.String(); !strings.Contains(body, `"content":"ok"`) {
		t.Fatal(body)
	}
	if len(kept()) != 0 {
		t.Fatal("kept with a command still running")
	}
	if log := strings.Join(b.processes(), ""); !strings.Contains(log, `"method":"thread/backgroundTerminals/list","params":{"threadId":"fresh-thread"}`) {
		t.Fatalf("not asked about this thread: %s", log)
	}
	assertProcessesExited(t, pids())

	// The list decides, not a list that could not be read in time.
	p, err := startAppProc(&appRun{}, b.dir, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer p.close()
	if err := p.initialize(); err != nil {
		t.Fatal(err)
	}
	if err := p.settle("fresh-thread"); err == nil || !strings.Contains(err.Error(), "still running") {
		t.Fatalf("settle: %v", err)
	}
}

// A subagent that speaks up after the turn is still at work with the turn's
// credentials.
func TestCodexWithALateSubagentIsNotUsedAgain(t *testing.T) {
	b := newWarmBench(t, "", "")
	late := filepath.Join(t.TempDir(), "late")
	t.Setenv("LATE", late)
	pids := b.install(appServerStub(reloaded, `[ -e "$LATE" ] || (n=0
while [ ! -e "$LATE" ] && [ $n -lt 1000 ]; do n=$((n+1)); /bin/sleep 0.01; done
`+subagentSpoke+`) &
`+answerOn("fresh-thread", "ok")))
	b.post(context.Background(), true)
	first := kept()
	if len(first) != 1 {
		t.Fatal("not kept")
	}
	b.write(late, "")
	waitUntilTrue(t, "the driver hears of the subagent", func() bool {
		first[0].proc.mu.Lock()
		defer first[0].proc.mu.Unlock()
		return first[0].proc.foreign
	})
	if body := b.post(context.Background(), true).Body.String(); !strings.Contains(body, `"content":"ok"`) {
		t.Fatal(body)
	}
	if n := len(pids()); n != 2 {
		t.Fatalf("%d processes, want a new one for the second turn", n)
	}
	assertProcessesExited(t, pids()[:1])
}

// replacedBench has a kept process that will not take the next turn. While the
// driver closes it, it writes $CLOSING and stays until $GO is there.
func replacedBench(t *testing.T) (b *warmBench, pids func() []int, closing, proceed string) {
	t.Helper()
	b = newWarmBench(t, "", "")
	dir := t.TempDir()
	closing, proceed = filepath.Join(dir, "closing"), filepath.Join(dir, "go")
	t.Setenv("CLOSING", closing)
	t.Setenv("GO", proceed)
	// resumeAs does not announce the unloading: the old configuration is kept.
	pids = b.install(appServerStub(resumeAs("fresh-thread"), answerOn("fresh-thread", "ok")) + `: > "$CLOSING"
while [ ! -e "$GO" ]; do /bin/sleep 0.01; done
`)
	b.post(context.Background(), true)
	if len(kept()) != 1 {
		t.Fatal("not kept")
	}
	return b, pids, closing, proceed
}

func TestStoppingWhileCodexIsReplacedStartsNoTurn(t *testing.T) {
	b, pids, closing, proceed := replacedBench(t)
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	over := make(chan struct{})
	go func() { defer close(over); b.post(ctx, true) }()
	waitUntilTrue(t, "the old process is being closed", func() bool { return fileExists(closing) })
	stop()
	waitUntilTrue(t, "the stop reaches the turn", func() bool {
		appRunsMu.Lock()
		defer appRunsMu.Unlock()
		for _, run := range appRuns {
			run.mu.Lock()
			killed := run.killed
			run.mu.Unlock()
			if killed {
				return true
			}
		}
		return false
	})
	b.write(proceed, "")
	finishesInTime(t, func() { <-over })
	if n := strings.Count(strings.Join(b.processes(), ""), `"method":"turn/start"`); n != 1 {
		t.Fatalf("%d turns ran, want only the first message's", n)
	}
	waitUntilTrue(t, "the new process notes its pid", func() bool { return len(pids()) == 2 })
	assertProcessesExited(t, pids())
	assertNoRunLeft(t)
}

func TestCodexThatCannotBeReplacedIsReported(t *testing.T) {
	b, pids, closing, proceed := replacedBench(t)
	var rec *httptest.ResponseRecorder
	over := make(chan struct{})
	go func() { defer close(over); rec = b.post(context.Background(), true) }()
	waitUntilTrue(t, "the old process is being closed", func() bool { return fileExists(closing) })
	if err := os.Remove(filepath.Join(b.dir, "codex")); err != nil {
		t.Fatal(err)
	}
	b.write(proceed, "")
	finishesInTime(t, func() { <-over })
	body := rec.Body.String()
	if !strings.Contains(body, "failed to start codex") || !strings.Contains(body, `"x_relay_error":true`) || !strings.Contains(body, "data: [DONE]") {
		t.Fatal(body)
	}
	assertProcessesExited(t, pids())
	assertNoRunLeft(t)
}

// codex counts a thread's tokens from its beginning. What a failed turn spent
// belongs to that turn, not to the next one.
func TestFailedTurnIsMetered(t *testing.T) {
	const used = `say '{"method":"thread/tokenUsage/updated","params":{"threadId":"fresh-thread","tokenUsage":{"total":{"inputTokens":%d,"cachedInputTokens":0,"outputTokens":%d}}}}'
`
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			b := newWarmBench(t, "", "")
			b.install(appServerStub(reloaded, `if [ ! -e "$FAILED" ]; then
: > "$FAILED"
`+turnBegun+fmt.Sprintf(used, 100, 10)+`say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"overloaded"}}}}'
else
`+fmt.Sprintf(used, 150, 15)+answerOn("fresh-thread", "ok")+`
fi`))
			t.Setenv("FAILED", filepath.Join(t.TempDir(), "failed"))
			oldMeter := meter
			meter = newUsageMeter(t.TempDir())
			t.Cleanup(func() { meter = oldMeter })

			before := stats.Snapshot()
			body := b.post(context.Background(), stream).Body.String()
			if !strings.Contains(body, "overloaded") {
				t.Fatal(body)
			}
			// A failed answer without a stream has no usage field; the node's
			// totals have it either way.
			if stream && !strings.Contains(body, `"prompt_tokens":100,"completion_tokens":10`) {
				t.Errorf("failed turn: %s", body)
			}
			after := stats.Snapshot()
			if in, out := after.InputTokens-before.InputTokens, after.OutputTokens-before.OutputTokens; in != 100 || out != 10 {
				t.Errorf("metered %d and %d tokens for the failed turn", in, out)
			}
			body = b.post(context.Background(), stream).Body.String()
			if !strings.Contains(body, `"ok"`) || !strings.Contains(body, `"prompt_tokens":50,"completion_tokens":5`) {
				t.Errorf("next turn: %s", body)
			}
		})
	}
}

// The next message could not continue this thread, so the turn must not look
// like an ordinary answer.
func TestThreadThatCannotBeBoundFailsTheTurn(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			b := newWarmBench(t, reloaded, answerOn("fresh-thread", "the answer"))
			// A file where the directory belongs stops root as well.
			notADir := filepath.Join(t.TempDir(), "sessions")
			b.write(notADir, "")
			threads = newThreadMap(notADir) // the bench restores it
			rec := b.post(context.Background(), stream)
			body := rec.Body.String()
			if !strings.Contains(body, "session persistence failed: ") {
				t.Fatal(body)
			}
			if !stream {
				if rec.Code != 500 {
					t.Fatalf("code=%d", rec.Code)
				}
				return
			}
			if !strings.Contains(body, `"finish_reason":"error"`) || strings.Contains(body, `"finish_reason":"stop"`) || !strings.Contains(body, "the answer") {
				t.Fatal(body)
			}
		})
	}
}
