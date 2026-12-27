//go:build go1.25

package main

import (
	"log"
	"net/http/httptest"
	"os/exec"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"clawrelay-api/pkg/proc"
)

// Nothing here waits for real: testing/synctest (Go 1.25) moves the clock on as
// soon as every goroutine waits. A goroutine reading from a live process does
// not count as waiting, so the driver's reader is put to sleep instead, in the
// log line that a malformed notice makes it write.
type sleepyLog time.Duration

func (d sleepyLog) Write(p []byte) (int, error) {
	if strings.Contains(string(p), "[CODEX PARSE ERR]") {
		time.Sleep(time.Duration(d))
	}
	return len(p), nil
}

// hearNothingFor keeps what the CLI says next from the driver for d. The log is
// held meanwhile: a driver that writes to it stops the test clock for good, which
// is reported here instead of hanging the run. Call it outside the test clock.
func hearNothingFor(t *testing.T, d time.Duration) {
	t.Helper()
	old := log.Writer()
	log.SetOutput(sleepyLog(d))
	hung := time.AfterFunc(time.Minute, func() { panic(t.Name() + ": the test clock stands still") })
	t.Cleanup(func() {
		hung.Reset(5 * time.Second) // a reader left asleep still holds the log
		log.SetOutput(old)
		hung.Stop()
	})
}

// platformSilenceLimit is how long the platform and the node agent wait for the
// next byte before they give the turn up.
const platformSilenceLimit = 120 * time.Second

// gapRecorder remembers the longest time without a byte sent to the user's side.
type gapRecorder struct {
	*httptest.ResponseRecorder
	last time.Time
	gap  time.Duration
	sent int
}

func newGapRecorder() *gapRecorder {
	return &gapRecorder{ResponseRecorder: httptest.NewRecorder(), last: time.Now()}
}

// Flush is what sends the bytes: one written but not flushed stays in the driver.
func (r *gapRecorder) Flush() {
	if r.Body.Len() > r.sent {
		r.gap = max(r.gap, time.Since(r.last))
		r.last, r.sent = time.Now(), r.Body.Len()
	}
	r.ResponseRecorder.Flush()
}

// staysAlive fails unless keepalives filled the silence with room to spare.
func (r *gapRecorder) staysAlive(t *testing.T) {
	t.Helper()
	if r.gap > platformSilenceLimit/2 || !strings.Contains(r.Body.String(), ": keepalive\n\n") {
		t.Errorf("%s without a byte, the turn is given up after %s:\n%s", r.gap, platformSilenceLimit, r.Body)
	}
}

func TestStreamStaysAliveWhileCodexIsSilent(t *testing.T) {
	const silence = `say '{"method":"item/started","params":"falls silent"}'
`
	const building = `say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"agentMessage","id":"b","text":"building"}}}'
`
	const startThread = `*'"method":"thread/start"'*) `
	for name, script := range map[string]string{
		"before the first word": strings.Replace(appServerStub("", answerOn("fresh-thread", "built")), startThread, startThread+silence, 1),
		"after the first word":  appServerStub("", building+silence+answerOn("fresh-thread", "built")),
	} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			dir := fakeCodex(t, "exec 2>&-\n"+script)
			// The stub answers turn/start only after its silence: any longer, and
			// the driver gives the start up.
			hearNothingFor(t, startTimeout-10*time.Second)
			input := buildCodexInput(appRequest("s"), "m", "", "")
			synctest.Test(t, func(t *testing.T) {
				rec := newGapRecorder()
				handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "m", false, dir, nil, "s", nil)
				rec.staysAlive(t)
				body := rec.Body.String()
				building, alive, built := strings.Index(body, `"building"`), strings.Index(body, ": keepalive"), strings.Index(body, `"built"`)
				if (building >= 0) != (name == "after the first word") || building > alive || built < alive || !strings.Contains(body, `"finish_reason":"stop"`) {
					t.Error(body)
				}
			})
		})
	}
}

// Stopping gives codex 8 seconds for the interrupt and 5 more to go once its
// stdin is closed. Until it is gone the session is held, and its next message
// waits.
func TestStoppedCodexThatDoesNotEndIsKilledInTime(t *testing.T) {
	// Reads nothing, answers nothing, and an interrupt does not end it.
	cmd := exec.Command("/bin/sh", "-c", "trap '' INT; echo ready; exec /bin/sleep 300")
	proc.SetNewProcessGroup(cmd)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	pid := cmd.Process.Pid
	if _, err := stdout.Read(make([]byte, 16)); err != nil {
		t.Fatal(err)
	}
	var gone, rescued atomic.Bool
	timer := time.AfterFunc(15*time.Second, func() { // a broken driver fails the test instead of hanging it
		if !gone.Load() {
			rescued.Store(true)
			_ = syscall.Kill(pid, syscall.SIGKILL)
		}
	})
	defer timer.Stop()

	synctest.Test(t, func(t *testing.T) {
		p := &appProc{cmd: cmd, stdin: stdin, stderr: &tailBuffer{limit: stderrTailBytes}, pending: map[string]chan appMessage{},
			exited: make(chan struct{}), reaped: make(chan struct{})}
		run := &appRun{proc: p, thread: "t", turn: "u1", lines: make(chan string), done: make(chan struct{}), turnDone: make(chan struct{})}
		p.run = run
		handle := &exec.Cmd{}
		appRunsMu.Lock()
		appRuns[handle] = run
		appRunsMu.Unlock()
		defer func() {
			appRunsMu.Lock()
			delete(appRuns, handle)
			appRunsMu.Unlock()
		}()
		stopped := time.Now()
		go func() { // stands in for the driver's reader, see sleepyLog
			var status syscall.WaitStatus
			options := syscall.WNOHANG
			for {
				if got, err := syscall.Wait4(pid, &status, options, nil); got == pid || (err != nil && err != syscall.EINTR) {
					break
				}
				if time.Since(stopped) > time.Minute {
					options = 0 // long overdue: wait for the rescue above
				}
				time.Sleep(time.Second)
			}
			gone.Store(true)
			close(p.exited)
			close(p.reaped)
			close(run.done)
			run.closeLines()
		}()
		abortCodexAndHarvest(handle, run.lines, "m", "s")
		if !gone.Load() {
			t.Error("the turn ended while codex was still running")
		}
	})
	if rescued.Load() {
		t.Fatal("the driver left the stopped codex running")
	}
}
