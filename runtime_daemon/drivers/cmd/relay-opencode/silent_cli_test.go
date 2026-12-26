//go:build go1.25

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
// log line that a stderr line makes it write.
type sleepyLog time.Duration

func (d sleepyLog) Write(p []byte) (int, error) {
	if strings.Contains(string(p), "falls silent") {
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

// killWhenStuck ends the process whose pid is in file when the driver does not,
// so that a broken driver fails the test instead of hanging it. rescued says
// whether it had to. Call it outside the test clock.
func killWhenStuck(t *testing.T, file string) (rescued *atomic.Bool) {
	t.Helper()
	rescued = &atomic.Bool{}
	timer := time.AfterFunc(15*time.Second, func() {
		if pid := pidIn(file); pid > 0 {
			rescued.Store(true)
			_ = syscall.Kill(-pid, syscall.SIGKILL)
		}
	})
	t.Cleanup(func() { timer.Stop() })
	return rescued
}

func pidIn(file string) (pid int) {
	data, _ := os.ReadFile(file)
	_, _ = fmt.Sscan(string(data), &pid)
	return pid
}

func chatBody(fields map[string]any) *bytes.Reader {
	body := map[string]any{"stream": true, "session_id": "client", "messages": []map[string]string{{"role": "user", "content": "hi"}}}
	for key, value := range fields {
		body[key] = value
	}
	raw, _ := json.Marshal(body)
	return bytes.NewReader(raw)
}

func TestStreamStaysAliveWhileOpencodeIsSilent(t *testing.T) {
	const silence = "exec >&-; echo 'falls silent' >&2\n"
	const answer = `echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"building"}}'
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`
	for name, script := range map[string]string{"before the first word": silence, "after the first word": answer + silence} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			fakeOpencode(t, "cat >/dev/null\n"+script)
			hearNothingFor(t, 5*time.Minute)
			synctest.Test(t, func(t *testing.T) {
				rec := newGapRecorder()
				chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", chatBody(nil)))
				rec.staysAlive(t)
				body := rec.Body.String()
				if said := strings.Index(body, "building"); (said >= 0) != (name == "after the first word") || said > strings.Index(body, ": keepalive") || !strings.HasSuffix(body, "data: [DONE]\n\n") {
					t.Error(body)
				}
			})
		})
	}
	// A topic waits for the group's turn, which may take as long.
	t.Run("waiting for the turn it continues", func(t *testing.T) {
		withSessionState(t)
		fakeOpencode(t, "cat >/dev/null\n"+answer)
		if err := bindings.Set("group", "ses_group"); err != nil {
			t.Fatal(err)
		}
		synctest.Test(t, func(t *testing.T) {
			release, err := proc.AcquireSession(context.Background(), "group")
			if err != nil {
				t.Fatal(err)
			}
			time.AfterFunc(5*time.Minute, release)
			rec := newGapRecorder()
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", chatBody(map[string]any{"fork_session_id": "group"})))
			rec.staysAlive(t)
			if body := rec.Body.String(); strings.LastIndex(body, ": keepalive") > strings.Index(body, "building") {
				t.Error(body)
			}
		})
	})
}

// Until the CLI is gone the session is held, and its next message waits.
func TestStoppedOpencodeThatDoesNotEndIsKilledInTime(t *testing.T) {
	for name, words := range map[string]string{"before the first word": "", "at work": `echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"working"}}'
`} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			pidFile := filepath.Join(t.TempDir(), "pid")
			fakeOpencode(t, `trap '' INT
echo $$ > '`+pidFile+`'
cat >/dev/null
`+words+`exec >&-; echo 'falls silent' >&2
exec sleep 300
`)
			hearNothingFor(t, 30*time.Second)
			rescued := killWhenStuck(t, pidFile)
			synctest.Test(t, func(t *testing.T) {
				ctx, stop := context.WithCancel(context.Background())
				time.AfterFunc(time.Second, stop)
				rec := newGapRecorder()
				chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", chatBody(nil)).WithContext(ctx))
				if strings.Contains(rec.Body.String(), "working") != (words != "") {
					t.Errorf("stopped at the wrong moment: %s", rec.Body)
				}
			})
			if rescued.Load() || syscall.Kill(pidIn(pidFile), 0) != syscall.ESRCH {
				t.Fatal("the driver left the stopped CLI running")
			}
			release, free := proc.TryAcquireSession("client")
			if !free {
				t.Fatal("the session is still taken")
			}
			release()
		})
	}
}
