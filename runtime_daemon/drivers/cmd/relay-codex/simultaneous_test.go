package main

import (
	"context"
	"encoding/json"
	"log"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// startAtLock starts call while the test holds a lock call needs, and returns
// once it waits for that lock. A call that takes no lock has ended by then.
func startAtLock(t *testing.T, call func()) (done chan struct{}) {
	t.Helper()
	done = make(chan struct{})
	go lockedCall(call, done)
	waitsOrEnds(t, done, ".lockedCall(", "sync.(*Mutex).lockSlow")
	return done
}

func lockedCall(call func(), done chan struct{}) {
	defer close(done)
	call()
}

// waitsOrEnds returns once a goroutine running the function caller is inside
// the function wait, or done is closed.
func waitsOrEnds(t *testing.T, done <-chan struct{}, caller, wait string) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
		select {
		case <-done:
			return
		default:
		}
		stacks := make([]byte, 1<<20)
		for _, stack := range strings.Split(string(stacks[:runtime.Stack(stacks, true)]), "\n\n") {
			if strings.Contains(stack, caller) && strings.Contains(stack, wait) {
				return
			}
		}
	}
	// Not fatal: the caller holds what the call waits for and must let go first.
	t.Error("the call neither waits nor ends")
}

func finishes(t *testing.T, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the call did not go on")
	}
}

// slowLog holds whoever logs a line with marker until open is closed.
type slowLog struct {
	marker  string
	reached chan struct{}
	open    chan struct{}
	once    sync.Once
}

func (s *slowLog) Write(p []byte) (int, error) {
	if strings.Contains(string(p), s.marker) {
		close(s.reached)
		<-s.open
	}
	return len(p), nil
}

func (s *slowLog) release() { s.once.Do(func() { close(s.open) }) }

func holdLogAt(t *testing.T, marker string) *slowLog {
	s := &slowLog{marker: marker, reached: make(chan struct{}), open: make(chan struct{})}
	old := log.Writer()
	log.SetOutput(s)
	t.Cleanup(func() {
		s.release() // or a test that failed early would wait for the log for good
		log.SetOutput(old)
	})
	return s
}

// Codex prints an error just as a kept process is put on the next turn or the
// reason of a failure is read.
func TestErrorOutputIsReadAndWrittenWhole(t *testing.T) {
	var read string
	for name, c := range map[string]struct {
		call func(*tailBuffer)
		want string
	}{
		"new line":  {func(b *tailBuffer) { b.add("new") }, "halfway\nnew\n"},
		"next turn": {func(b *tailBuffer) { (&appProc{stderr: b}).serve(nil, nil) }, ""},
		"read":      {func(b *tailBuffer) { read = b.String() }, "halfway\n"},
	} {
		t.Run(name, func(t *testing.T) {
			b := &tailBuffer{limit: 100}
			b.mu.Lock()
			done := startAtLock(t, func() { c.call(b) })
			b.buf = []byte("halfway\n")
			b.mu.Unlock()
			finishes(t, done)
			if got := b.String(); got != c.want {
				t.Fatalf("kept %q, want %q", got, c.want)
			}
		})
	}
	if read != "halfway\n" {
		t.Fatalf("read %q", read)
	}
}

// The reason of a failure is often the last thing codex prints; the turn must
// not be judged before it was read.
func TestFailureIsJudgedAfterTheLastErrorLine(t *testing.T) {
	// The process prints the reason and ends while its first line is still
	// being taken in.
	const script = `echo noise >&2
i=0; while [ ! -e "${0%/*}/go" ] && [ $i -lt 1000 ]; do /bin/sleep 0.01; i=$((i+1)); done
echo 'the reason' >&2
`
	for name, c := range map[string]struct {
		input  func() codexInput
		waiter string
	}{
		"exec":       {func() codexInput { return codexInput{} }, "launchCodex.func"},
		"app-server": {func() codexInput { return buildCodexInput(appRequest("s-reason"), "m", "", "") }, "startAppProc.func"},
	} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			dir := fakeCodex(t, script)
			slow := holdLogAt(t, "noise")
			_, lines, _, stderrTail, err := launchCodex(c.input(), dir, nil)
			if err != nil {
				t.Fatal(err)
			}
			var tail string
			judged := make(chan struct{})
			go func() {
				defer close(judged)
				for range lines {
				}
				tail = stderrTail()
			}()
			finishes(t, slow.reached)
			if err := os.WriteFile(filepath.Join(dir, "go"), nil, 0600); err != nil {
				t.Fatal(err)
			}
			waitsOrEnds(t, judged, c.waiter, "sync.(*WaitGroup).Wait")
			slow.release()
			finishes(t, judged)
			if !strings.Contains(tail, "the reason") {
				t.Fatalf("tail=%q", tail)
			}
		})
	}
}

// Two turns reach a long thread at once: compacted twice at the same time, its
// history would be rewritten by both.
func TestTurnsArrivingTogetherShareOneCompaction(t *testing.T) {
	var calls atomic.Int32
	old := runCompaction
	runCompaction = func(context.Context, string, string, string, string, string) error {
		calls.Add(1)
		return nil
	}
	t.Cleanup(func() { runCompaction = old })
	writeContextRollout(t, "t-together", 400000, 475000)

	compactMu.Lock()
	var got *compactJob
	second := startAtLock(t, func() { got = ensureCompaction("t-together", "", "", "", 0) })
	first := &compactJob{done: make(chan struct{})}
	compactJobs["t-together"] = first
	compactMu.Unlock()
	finishes(t, second)
	if got != nil && got != first {
		finishes(t, got.done)
	}
	compactMu.Lock()
	delete(compactJobs, "t-together")
	compactMu.Unlock()
	if got != first || calls.Load() != 0 {
		t.Fatalf("the second turn started a compaction of its own (%d)", calls.Load())
	}
}

// The process that answers can be a second one, started because the first
// found no conversation to continue. Leaving must end that one.
func TestLeavingAfterANewStartEndsTheNewProcess(t *testing.T) {
	withSessionState(t)
	pidFile := filepath.Join(t.TempDir(), "pid")
	work := fakeCodex(t, appServerStub(staleResume, `echo $$ > '`+pidFile+`'; `+turnBegun))
	if err := threads.Set("s-new", "dead-thread"); err != nil {
		t.Fatal(err)
	}
	body, _ := json.Marshal(map[string]any{"session_id": "s-new", "working_dir": work, "messages": []map[string]string{{"role": "user", "content": "hi"}}})
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	left := make(chan struct{})
	go func() {
		defer close(left)
		chatCompletionsHandler(httptest.NewRecorder(), httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(string(body))).WithContext(ctx))
	}()
	pid := readPIDs(t, pidFile, 1)[0]
	t.Cleanup(func() {
		if !processGone(pid) {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			<-left
		}
	})
	// Bound once the driver has taken in the new process's first event.
	for deadline := time.Now().Add(10 * time.Second); threads.Get("s-new") != "fresh-thread"; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the new conversation did not start")
		}
	}
	leave()
	finishes(t, left)
	if !processGone(pid) {
		t.Fatal("codex goes on after the user left")
	}
}
