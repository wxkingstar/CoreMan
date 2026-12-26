package main

import (
	"context"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"
)

// The user can leave after the first process ended and before the second one
// runs. Nobody would stop that one, and the session would stay busy. Run with
// -race: the disconnect watcher must not touch the second process's output.
func TestLeavingDuringTheThreadRestartStopsTheNewProcess(t *testing.T) {
	withSessionState(t)
	pidFile := filepath.Join(t.TempDir(), "pid")
	work := fakeCodex(t, appServerStub(staleResume, `echo $$ > '`+pidFile+`'; `+turnBegun))
	req := appRequest("s-restart")
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	restarted := false
	left := make(chan struct{})
	go func() {
		defer close(left)
		r := httptest.NewRequest("POST", "/v1/chat/completions", nil).WithContext(ctx)
		handleNonStreamResponse(httptest.NewRecorder(), r, buildCodexInput(req, "m", "dead-thread", ""), "r", 1, "m", work, nil, req.SessionID, func() codexInput {
			restarted = true
			leave()
			// Go on once the watcher has stopped the first process.
			for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(time.Millisecond) {
				stacks := make([]byte, 1<<20)
				if !strings.Contains(string(stacks[:runtime.Stack(stacks, true)]), "handleNonStreamResponse.func") {
					break
				}
				if time.Now().After(deadline) {
					t.Error("the disconnect watcher goes on")
					break
				}
			}
			return buildCodexInput(req, "m", "", "")
		})
	}()
	select {
	case <-left:
	case <-time.After(10 * time.Second):
		t.Error("the new process goes on after the user left")
		var pid int
		data, _ := os.ReadFile(pidFile)
		if _, _ = fmt.Sscan(string(data), &pid); pid > 0 {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			<-left
		}
		return
	}
	if !restarted {
		t.Fatal("no second process was started")
	}
}
