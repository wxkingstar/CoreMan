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
	"clawrelay-api/pkg/sessions"
)

// Nothing here waits for real: testing/synctest (Go 1.25) moves the clock on as
// soon as every goroutine waits. A goroutine reading from a live process does
// not count as waiting, so the driver's reader is put to sleep instead, in the
// log line that a line that is not JSON makes it write.
type sleepyLog time.Duration

func (d sleepyLog) Write(p []byte) (int, error) {
	if strings.Contains(string(p), "[AGY PARSE ERR]") {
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

// silentAnswer installs an agy that does first, says something the reader falls
// asleep on, then does afterwards: before it opens the session, or once it said "building".
func silentAnswer(t *testing.T, early bool, first, afterwards string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "agy")
	silence := first + "\necho '{falls silent'\n" + afterwards
	opening, working := "", silence
	if early {
		opening, working = silence, ""
	}
	script := `#!/bin/sh
exec 2>&-
answer() { printf '{"jsonrpc":"2.0","id":%s,"result":%s}\n' "$id" "$1"; }
while IFS= read -r line; do
  id=${line#*'"id":'}; id=${id%%,*}
  case "$line" in
    *'"method":"session/new"'*)
      ` + opening + `
      answer '{"sessionId":"aaaaaaaa-0000-4000-8000-000000000001"}' ;;
    *'"method":"session/prompt"'*)
      echo '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"building"}}}}'
      ` + working + `
      answer '{"stopReason":"end_turn"}' ;;
    *'"id":'*) answer '{}' ;;
  esac
done
`
	if err := os.WriteFile(path, []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	oldBinary, oldBindings, oldStore := agyBinary, bindings, sessionStore
	agyBinary, sessionStore = path, sessions.New(t.TempDir())
	bindings = newSessionMap(sessionStore.AbsDir())
	t.Cleanup(func() { agyBinary, bindings, sessionStore = oldBinary, oldBindings, oldStore })
}

func chatBody(workingDir string) *bytes.Reader {
	raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": "client", "working_dir": workingDir, "messages": user("build it")})
	return bytes.NewReader(raw)
}

// Opening the session connects its MCP servers, which may take minutes too.
func TestStreamStaysAliveWhileAntigravityIsSilent(t *testing.T) {
	for _, early := range []bool{true, false} {
		t.Run(map[bool]string{true: "before the first word", false: "after the first word"}[early], func(t *testing.T) {
			silentAnswer(t, early, "", "")
			work := t.TempDir()
			hearNothingFor(t, 150*time.Second)
			synctest.Test(t, func(t *testing.T) {
				rec := newGapRecorder()
				chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", chatBody(work)))
				rec.staysAlive(t)
				body := rec.Body.String()
				if s := summarize(t, body); s.text != "building" || s.finish != "stop" || (strings.Index(body, "building") > strings.Index(body, ": keepalive")) != early {
					t.Errorf("%+v\n%s", s, body)
				}
			})
		})
	}
}

// Until the CLI is gone the session is held, and its next message waits.
func TestStoppedAntigravityThatDoesNotEndIsKilledInTime(t *testing.T) {
	for _, early := range []bool{true, false} {
		t.Run(map[bool]string{true: "before the first word", false: "at work"}[early], func(t *testing.T) {
			pidFile := filepath.Join(t.TempDir(), "pid")
			silentAnswer(t, early, "trap '' INT; echo $$ > '"+pidFile+"'", "exec sleep 300")
			work := t.TempDir()
			hearNothingFor(t, 30*time.Second)
			rescued := killWhenStuck(t, pidFile)
			synctest.Test(t, func(t *testing.T) {
				ctx, stop := context.WithCancel(context.Background())
				time.AfterFunc(time.Second, stop)
				rec := newGapRecorder()
				chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", chatBody(work)).WithContext(ctx))
				if strings.Contains(rec.Body.String(), "building") == early {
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
