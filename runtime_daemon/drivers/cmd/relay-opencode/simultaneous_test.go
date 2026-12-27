package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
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

// A command that is killed for taking too long may still be printing while the
// reason is read.
func TestErrorOutputIsReadAndWrittenWhole(t *testing.T) {
	b := &tailBuffer{limit: 100}
	b.mu.Lock()
	var read string
	reading := startAtLock(t, func() { read = b.String() })
	b.buf = []byte("halfway\n")
	b.mu.Unlock()
	finishes(t, reading)
	b.mu.Lock()
	writing := startAtLock(t, func() { b.add("new") })
	b.buf = []byte("halfway\nmore\n")
	b.mu.Unlock()
	finishes(t, writing)
	if read != "halfway\n" || b.String() != "halfway\nmore\nnew\n" {
		t.Fatalf("read %q, kept %q", read, b.String())
	}
}

// The reason of a failure is often the last thing opencode prints; the turn
// must not be judged before it was read.
func TestFailureIsJudgedAfterTheLastErrorLine(t *testing.T) {
	useGeneration(t, 1)
	// The process prints the reason and ends while its first line is still
	// being taken in.
	dir := fakeOpencode(t, `echo noise >&2
i=0; while [ ! -e "${0%/*}/go" ] && [ $i -lt 1000 ]; do sleep 0.01; i=$((i+1)); done
echo 'Error: the reason' >&2
`)
	slow := holdLogAt(t, "noise")
	run, err := launchOpencode(opencodeInput{}, "", nil)
	if err != nil {
		t.Fatal(err)
	}
	var tail string
	judged := make(chan struct{})
	go func() {
		defer close(judged)
		for range run.lines {
		}
		tail = run.stderrTail()
	}()
	finishes(t, slow.reached)
	if err := os.WriteFile(filepath.Join(dir, "go"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	waitsOrEnds(t, judged, "launchOpencode.func", "sync.(*WaitGroup).Wait")
	slow.release()
	finishes(t, judged)
	if !strings.Contains(tail, "the reason") {
		t.Fatalf("tail=%q", tail)
	}
}

// Requests that arrive together ask the CLI once and all get its answer.
func TestRequestsTogetherCheckTheVersionOnce(t *testing.T) {
	useGeneration(t, 1)
	var checks atomic.Int32
	asked, answer := make(chan struct{}), make(chan struct{})
	detectGeneration = func() int {
		if checks.Add(1) == 1 {
			close(asked)
			<-answer
		}
		return 1
	}
	first := make(chan struct{})
	var got [2]int
	go func() {
		defer close(first)
		got[0] = cliGeneration()
	}()
	finishes(t, asked)
	second := startAtLock(t, func() { got[1] = cliGeneration() })
	close(answer)
	finishes(t, first)
	finishes(t, second)
	if checks.Load() != 1 || got != [2]int{1, 1} {
		t.Fatalf("%d checks, versions %v", checks.Load(), got)
	}
}

// The CLI is upgraded under a running driver, which has to notice in time.
func TestUpgradedCLIIsNoticed(t *testing.T) {
	useGeneration(t, 1)
	before := cliGeneration()
	detectGeneration = func() int { return 2 }
	generation.Lock()
	generation.at = generation.at.Add(-generationTTL)
	generation.Unlock()
	if after := cliGeneration(); before != 1 || after != 2 {
		t.Fatalf("version %d, after the upgrade %d", before, after)
	}
}

// heldCLI is a 2.x CLI whose first call of command waits until answer is
// called; script answers every call.
func heldCLI(t *testing.T, command, script string) (asked <-chan struct{}, answer func(), calls func() []string) {
	t.Helper()
	useGeneration(t, 2)
	dir := fakeOpencode(t, fmt.Sprintf(`here=$(dirname "$0")
echo "$1 $2" >> "$here/calls.txt"
if [ "$1" = %s ] && mkdir "$here/asked" 2>/dev/null; then
  i=0; while [ ! -e "$here/answer" ] && [ $i -lt 1000 ]; do sleep 0.01; i=$((i+1)); done
fi
%s
`, command, script))
	reached := make(chan struct{})
	go func() {
		defer close(reached)
		for i := 0; i < 2000; i++ {
			if _, err := os.Stat(filepath.Join(dir, "asked")); err == nil {
				return
			}
			time.Sleep(5 * time.Millisecond)
		}
	}()
	return reached, func() {
			if err := os.WriteFile(filepath.Join(dir, "answer"), nil, 0600); err != nil {
				t.Error(err)
			}
		}, func() []string {
			data, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
			return strings.Split(strings.TrimSpace(string(data)), "\n")
		}
}

// Every request for the model list starts a CLI while none is known; those
// that arrive together must share one.
func TestRequestsTogetherListTheModelsOnce(t *testing.T) {
	resetModels(t)
	asked, answer, calls := heldCLI(t, "models", "echo opencode-go/x")
	var got [2][]string
	first := make(chan struct{})
	go func() {
		defer close(first)
		got[0] = listModels()
	}()
	finishes(t, asked)
	second := startAtLock(t, func() { got[1] = listModels() })
	answer()
	finishes(t, first)
	finishes(t, second)
	want := []string{"opencode/opencode-go/x"}
	if !reflect.DeepEqual(got, [2][]string{want, want}) || len(calls()) != 1 {
		t.Fatalf("models=%v calls=%q", got, calls())
	}
}

// Two turns start right after the node changed seats: the key is imported once,
// and neither runs before it is in use.
func TestTurnsTogetherImportTheSeatKeyOnce(t *testing.T) {
	seat := t.TempDir()
	t.Setenv(seatHomeEnv, seat)
	if err := os.MkdirAll(filepath.Join(seat, "opencode"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(seat, "opencode", "auth.json"), []byte(`{"opencode-go":{"type":"api","key":"demo-key"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	asked, answer, calls := heldCLI(t, "auth", `[ "$2" = list ] && echo '[]'; exit 0`)
	first := make(chan struct{})
	go func() {
		defer close(first)
		ensureSeatCredential()
	}()
	finishes(t, asked)
	second := startAtLock(t, ensureSeatCredential)
	select {
	case <-second:
		t.Error("the second turn did not wait for the key")
	default:
	}
	answer()
	finishes(t, first)
	finishes(t, second)
	if got := calls(); !reflect.DeepEqual(got, []string{"auth list", "auth import", "auth switch"}) {
		t.Fatalf("calls=%q", got)
	}
}

// A key replaced on the same seat is usually as long as the one before.
func TestReplacedSeatKeyIsImported(t *testing.T) {
	dir, calls := scriptedOpencode(t, "", "", `[ "$1 $2" = "auth list" ] && echo '[]'; exit 0`)
	seat := os.Getenv(seatHomeEnv)
	if err := os.MkdirAll(filepath.Join(seat, "opencode"), 0700); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(seat, "opencode", "auth.json")
	at := time.Now().Add(-time.Hour)
	for _, key := range []string{"demo-key-1", "demo-key-2"} {
		if err := os.WriteFile(file, []byte(`{"opencode-go":{"type":"api","key":"`+key+`"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		at = at.Add(time.Minute)
		if err := os.Chtimes(file, at, at); err != nil {
			t.Fatal(err)
		}
		_ = os.Remove(filepath.Join(dir, "calls.txt"))
		ensureSeatCredential()
		want := "auth switch opencode-go " + seatCredentialID(key) + " --standalone"
		if got := calls(); len(got) != 3 || got[2] != want {
			t.Fatalf("calls=%q, want the last to be %q", got, want)
		}
	}
}

// steerBench is a running turn whose server is played by the test. The first
// request of the method held waits until answer is closed.
type steerBench struct {
	*server
	asked, answer chan struct{}
	once          sync.Once
	posts         atomic.Int32
	deletes       atomic.Int32
	refuse        atomic.Bool  // answers no
	path          atomic.Value // of the last request
}

func (b *steerBench) release() { b.once.Do(func() { close(b.answer) }) }

func newSteerBench(t *testing.T, held string) *steerBench {
	t.Helper()
	b := &steerBench{asked: make(chan struct{}), answer: make(chan struct{})}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body) //nolint:errcheck
		count := &b.posts
		if r.Method == http.MethodDelete {
			count = &b.deletes
		}
		b.path.Store(r.URL.Path)
		if count.Add(1) == 1 && r.Method == held {
			close(b.asked)
			<-b.answer
		}
		if b.refuse.Load() {
			http.Error(w, "no", http.StatusBadRequest)
			return
		}
		fmt.Fprint(w, `{"data":{"id":"msg_1"}}`)
	}))
	t.Cleanup(ts.Close)
	t.Cleanup(b.release) // or a test that failed early would wait for the server for good
	b.server = &server{url: ts.URL, key: "client", uploads: t.TempDir(), session: "ses_a", delivered: map[string]bool{}}
	b.register(b.server)
	t.Cleanup(func() { b.register(nil) })
	return b
}

func (b *steerBench) register(s *server) {
	servers.Lock()
	defer servers.Unlock()
	if s == nil {
		delete(servers.m, "client")
	} else {
		servers.m["client"] = s
	}
}

func sendSteer(id string) error {
	return steer("client", id, openai.ChatMessage{Role: "user", Content: json.RawMessage(`"more"`)})
}

// The platform sends a message again when the first try has no answer yet; the
// model must not read it twice.
func TestMessageSentAgainWhileOnItsWayIsAddedOnce(t *testing.T) {
	b := newSteerBench(t, http.MethodPost)
	var err error
	first := make(chan struct{})
	go func() {
		defer close(first)
		err = sendSteer("m1")
	}()
	finishes(t, b.asked)
	var again error
	repeated := make(chan struct{})
	go func() {
		defer close(repeated)
		again = sendSteer("m1")
	}()
	finishes(t, repeated)
	if again != nil {
		t.Fatal(again)
	}
	// The answer is taken in while the messages are not in use elsewhere.
	b.mu.Lock()
	b.release()
	waitsOrEnds(t, first, ".steer(", "sync.(*Mutex).lockSlow")
	if b.messages[0].inbox != "" {
		t.Error("the message changed while the messages were in use")
	}
	b.mu.Unlock()
	finishes(t, first)
	if err != nil || b.posts.Load() != 1 || len(b.messages) != 1 || b.messages[0].inbox != "msg_1" {
		t.Fatalf("err=%v, sent %d times, %d messages", err, b.posts.Load(), len(b.messages))
	}

	// Both tries at the same moment.
	b.mu.Lock()
	second := startAtLock(t, func() { err = sendSteer("m2") })
	b.messages = append(b.messages, &steeredMessage{id: "m2"})
	b.mu.Unlock()
	finishes(t, second)
	if err != nil || b.posts.Load() != 1 {
		t.Fatalf("err=%v, sent %d times", err, b.posts.Load())
	}
}

// A message that was refused may be sent again. One without an answer may have
// arrived, and must not be.
func TestOnlyARefusedMessageCanBeSentAgain(t *testing.T) {
	b := newSteerBench(t, "")
	b.refuse.Store(true)
	if err := sendSteer("m1"); err == nil {
		t.Fatal("a refused message was reported as added")
	}
	b.refuse.Store(false)
	if err := sendSteer("m1"); err != nil || b.posts.Load() != 2 {
		t.Fatalf("err=%v, sent %d times", err, b.posts.Load())
	}

	old := local
	t.Cleanup(func() { local = old })
	local = &http.Client{Transport: noAnswer{}}
	if err := sendSteer("m2"); err == nil {
		t.Fatal("a message without an answer was reported as added")
	}
	local = old
	if err := sendSteer("m2"); err != nil || b.posts.Load() != 2 {
		t.Fatalf("err=%v, sent %d times", err, b.posts.Load())
	}
}

// noAnswer is a server that lets every request time out.
type noAnswer struct{}

func (noAnswer) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, context.DeadlineExceeded
}

// Before its prompt was delivered a turn has no session to add a message to;
// the sessions of its subagents come later and are not the turn's.
func TestMessageGoesToTheSessionOfTheTurn(t *testing.T) {
	b := newSteerBench(t, "")
	b.session = ""
	if err := sendSteer("m1"); err != errNoTurn || b.posts.Load() != 0 {
		t.Fatalf("err=%v, sent %d times", err, b.posts.Load())
	}
	for _, session := range []string{"ses_main", "ses_subagent"} {
		ev := serverEvent{Type: "session.inbox.delivered"}
		ev.Data.SessionID, ev.Data.InboxID = session, "msg_of_"+session
		b.observe(ev)
	}
	if err := sendSteer("m1"); err != nil {
		t.Fatal(err)
	}
	if got := b.path.Load(); got != "/api/session/ses_main/prompt" {
		t.Fatalf("sent to %v", got)
	}
}

// The turn ends while a message is on its way to it. Left in the session, the
// message would open the next turn, and the platform sends it again as well.
func TestTurnEndTakesBackAMessageStillOnItsWay(t *testing.T) {
	b := newSteerBench(t, http.MethodPost)
	var err error
	sent := make(chan struct{})
	go func() {
		defer close(sent)
		err = sendSteer("m1")
	}()
	finishes(t, b.asked)
	ended := make(chan struct{})
	go lockedCall(b.end, ended)
	waitsOrEnds(t, ended, ".lockedCall(", "sync.(*WaitGroup).Wait")
	b.release()
	finishes(t, sent)
	finishes(t, ended)
	if err != nil || b.deletes.Load() != 1 {
		t.Fatalf("err=%v, taken back %d times", err, b.deletes.Load())
	}
	if err := sendSteer("m2"); err != errNoTurn {
		t.Fatalf("the ended turn took a message: %v", err)
	}
}

// A stop and the end of the run both end the turn. The server is closed after
// either, so the later one must wait until the message was taken back.
func TestStopAndExitTogetherTakeMessagesBackOnce(t *testing.T) {
	b := newSteerBench(t, http.MethodDelete)
	if err := sendSteer("m1"); err != nil {
		t.Fatal(err)
	}
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		b.end()
	}()
	finishes(t, b.asked)
	exited := startAtLock(t, b.end)
	select {
	case <-exited:
		t.Error("the server may close before the message was taken back")
	default:
	}
	b.release()
	finishes(t, stopped)
	finishes(t, exited)
	if n := b.deletes.Load(); n != 1 {
		t.Fatalf("taken back %d times", n)
	}
}

// The server's events, the run's output and the end of the turn all use the
// messages of the turn, each from a goroutine of its own.
func TestMessagesOfATurnAreUsedByOneAtATime(t *testing.T) {
	b := newSteerBench(t, "")
	var delivered serverEvent
	delivered.Type = "session.inbox.delivered"
	delivered.Data.SessionID, delivered.Data.InboxID = "ses_a", "msg_1"

	b.mu.Lock()
	b.messages = []*steeredMessage{{id: "m1"}}
	event := startAtLock(t, func() { b.observe(delivered) })
	if b.delivered["msg_1"] {
		t.Error("a delivery was noted while the messages were in use")
	}
	b.mu.Unlock()
	finishes(t, event)

	b.mu.Lock()
	var read []string
	reading := startAtLock(t, func() { read = b.read() })
	b.messages[0].inbox = "msg_1" // the answer to the request comes last
	b.mu.Unlock()
	finishes(t, reading)
	if !reflect.DeepEqual(read, []string{"m1"}) {
		t.Fatalf("read=%v", read)
	}
	if again := b.read(); len(again) != 0 {
		t.Fatalf("reported once more: %v", again)
	}

	b.mu.Lock()
	b.sending.Add(1) // as a message being added does
	ended := startAtLock(t, b.end)
	if b.ended {
		t.Error("the turn ended while a message was being added")
	}
	b.messages = append(b.messages, &steeredMessage{id: "m2", inbox: "msg_2"})
	b.mu.Unlock()
	waitsOrEnds(t, ended, ".lockedCall(", "sync.(*WaitGroup).Wait")
	b.mu.Lock()
	b.sending.Done()
	waitsOrEnds(t, ended, ".lockedCall(", "sync.(*Mutex).lockSlow")
	b.delivered["msg_2"] = true // the model reads it at the last moment
	b.mu.Unlock()
	finishes(t, ended)
	if n := b.deletes.Load(); n != 0 {
		t.Fatalf("took %d read messages back", n)
	}
}

// Turns of different sessions start, end and take messages at the same time;
// each must find the server that is its own.
func TestServersOfTurnsAreFoundWhileOthersComeAndGo(t *testing.T) {
	b := newSteerBench(t, "")
	b.register(nil)
	servers.Lock()
	var err error
	message := startAtLock(t, func() { err = sendSteer("m1") })
	servers.m["client"] = b.server
	servers.Unlock()
	finishes(t, message)
	if err != nil || b.posts.Load() != 1 {
		t.Fatalf("the turn that just started missed its message: %v", err)
	}

	servers.Lock()
	ended := startAtLock(t, b.end)
	if servers.m["client"] != b.server {
		t.Error("a server was removed while the servers were in use")
	}
	servers.Unlock()
	finishes(t, ended)

	// A turn that ends late must not take the next one's server away.
	late := &server{key: "client", session: "ses_a"}
	next := newSteerBench(t, "")
	late.end()
	if err := sendSteer("m2"); err != nil || next.posts.Load() != 1 {
		t.Fatalf("the next turn missed its message: %v", err)
	}

	dir := fakeServe(t, "")
	servers.Lock()
	var started *server
	starting := startAtLock(t, func() {
		started, err = startServer("other", "", "", append(os.Environ(), "FAKE_OPENCODE_DIR="+dir))
	})
	if servers.m["other"] != nil {
		t.Error("a server was added while the servers were in use")
	}
	servers.Unlock()
	finishes(t, starting)
	if err != nil {
		t.Fatal(err)
	}
	started.end()
	started.close()
}

// The process that answers can be a second one, started because the first one's
// session or thinking level does not exist. Leaving must end that one.
func TestLeavingAfterANewStartEndsTheNewProcess(t *testing.T) {
	for name, c := range map[string]struct {
		refusal string
		extra   string
	}{
		"session gone":         {`echo 'Error: Session not found' >&2`, ""},
		"other thinking level": {`echo '{"type":"error","sessionID":"ses_a","error":{"type":"provider.no-route","message":"Variant unavailable for opencode-go/m: max"}}'`, `"effort":"max",`},
	} {
		t.Run(name, func(t *testing.T) {
			dir, _ := scriptedOpencode(t, "", `/bin/cat > /dev/null
if [ ! -e "$here/refused" ]; then : > "$here/refused"; `+c.refusal+`; exit 1; fi
echo $$ > "$here/pid"
echo '{"type":"step_start","sessionID":"ses_new","part":{"type":"step-start"}}'
exec sleep 300`, "")
			if err := bindings.Set("client", "ses_old"); err != nil {
				t.Fatal(err)
			}
			ctx, leave := context.WithCancel(context.Background())
			left := make(chan struct{})
			go func() {
				defer close(left)
				body := `{` + c.extra + `"model":"opencode/opencode-go/m","session_id":"client","messages":[{"role":"user","content":"hi"}]}`
				chatCompletionsHandler(httptest.NewRecorder(), httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)).WithContext(ctx))
			}()
			pid := 0
			t.Cleanup(func() {
				leave()
				if pid > 0 && !exited(pid) {
					_ = syscall.Kill(-pid, syscall.SIGKILL)
				}
				<-left
			})
			// Bound once the driver has taken in the new process's first event.
			for deadline := time.Now().Add(10 * time.Second); bindings.Get("client") != "ses_new"; time.Sleep(5 * time.Millisecond) {
				if time.Now().After(deadline) {
					t.Fatal("the second run did not start")
				}
			}
			if pid = pidIn(filepath.Join(dir, "pid")); pid == 0 {
				t.Fatal("the second run left no process id")
			}
			leave()
			finishes(t, left)
			if !exited(pid) {
				t.Fatal("opencode goes on after the user left")
			}
		})
	}
}

// goroutineEnds waits until no goroutine runs the function name.
func goroutineEnds(t *testing.T, name string) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
		stacks := make([]byte, 1<<20)
		if !strings.Contains(string(stacks[:runtime.Stack(stacks, true)]), name) {
			return
		}
	}
	t.Errorf("%s goes on", name)
}

// The user can also leave after the first process ended and before the second
// one runs. Nobody would stop that one, and the session would stay busy.
func TestLeavingWhileTheNewProcessStartsEndsIt(t *testing.T) {
	dir, _ := scriptedOpencode(t, "", `/bin/cat > /dev/null
if [ ! -e "$here/refused" ]; then : > "$here/refused"; echo 'Error: Session not found' >&2; exit 1; fi
echo $$ > "$here/pid"
exec sleep 300`, "")
	req := &openai.ChatCompletionRequest{SessionID: "client", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	const model = "opencode/opencode-go/m"
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	restarted := false
	left := make(chan struct{})
	go func() {
		defer close(left)
		r := httptest.NewRequest("POST", "/v1/chat/completions", nil).WithContext(ctx)
		handleNonStreamResponse(httptest.NewRecorder(), r, buildInput(req, model, "ses_old", "", ""), "r", 1, model, "", nil, "client", func() opencodeInput {
			restarted = true
			leave()
			goroutineEnds(t, "proc.WatchDisconnect.func") // the first process was stopped
			return buildInput(req, model, "", "", "")
		})
	}()
	t.Cleanup(func() {
		if pid := pidIn(filepath.Join(dir, "pid")); pid > 0 && !exited(pid) {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
		}
		<-left
	})
	finishes(t, left)
	if !restarted {
		t.Fatal("no second process was started")
	}
}

func pidIn(file string) (pid int) {
	data, _ := os.ReadFile(file)
	_, _ = fmt.Sscan(string(data), &pid)
	return pid
}
