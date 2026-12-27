package main

import (
	"bufio"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/proc"
)

// askInstalledCLI is the real detection, which TestMain replaces.
var askInstalledCLI = detectGeneration

func TestGenerationIsReadFromTheInstalledCLI(t *testing.T) {
	for name, c := range map[string]struct {
		answer    string
		found, as int
	}{
		"1.x":           {"echo 1.19.5", 1, 1},
		"2.x":           {"echo opencode v2.4.0", 2, 2},
		"no version":    {"echo", 0, 2},
		"broken binary": {"echo 1.19.5; exit 1", 0, 2},
	} {
		t.Run(name, func(t *testing.T) {
			fakeOpencode(t, `[ "$*" = --version ] || exit 2
`+c.answer+"\n")
			useGeneration(t, 1) // forgets what is known, and puts the stub back
			detectGeneration = askInstalledCLI
			if got := detectGeneration(); got != c.found {
				t.Errorf("found %d, want %d", got, c.found)
			}
			if got := cliGeneration(); got != c.as {
				t.Errorf("treated as %d.x, want %d.x", got, c.as)
			}
		})
	}
}

// A seat whose key could not be made the active one is tried again with the next
// turn: noted as done, the old account would stay in use until the key changes.
func TestSeatKeyIsTriedAgainUntilItIsActive(t *testing.T) {
	for _, failing := range []string{"import", "switch"} {
		t.Run(failing, func(t *testing.T) {
			useGeneration(t, 2)
			dir := fakeOpencode(t, `here=$(dirname "$0")
[ "$1 $2" = "auth list" ] && exit 0
echo "$2" >> "$here/calls.txt"
if [ "$2" = `+failing+` ] && [ ! -e "$here/failed" ]; then : > "$here/failed"; exit 1; fi
`)
			seat := t.TempDir()
			t.Setenv(seatHomeEnv, seat)
			if err := os.Mkdir(filepath.Join(seat, "opencode"), 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(seat, "opencode", "auth.json"), []byte(`{"opencode-go":{"type":"api","key":"sk-test"}}`), 0600); err != nil {
				t.Fatal(err)
			}
			calls := func() string {
				data, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
				return strings.Join(strings.Fields(string(data)), " ")
			}
			first := map[string]string{"import": "import", "switch": "import switch"}[failing]
			for turn, want := range []string{first, first + " import switch", first + " import switch"} {
				ensureSeatCredential()
				if got := calls(); got != want {
					t.Fatalf("after turn %d: %q, want %q", turn+1, got, want)
				}
			}
		})
	}
}

func exited(pid int) bool { return syscall.Kill(pid, 0) == syscall.ESRCH }

// A user who stops right after sending must not have the work done anyway.
func TestLeavingBeforeTheFirstEventKillsTheRun(t *testing.T) {
	dir := fakeOpencode(t, `sleep 300 &
printf '%s\n%s\n' $$ $! > "$(dirname "$0")/pids"
wait
`)
	withSessionState(t)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	left := make(chan struct{})
	go func() {
		defer close(left)
		body := `{"stream":true,"session_id":"s-left","messages":[{"role":"user","content":"hi"}]}`
		chatCompletionsHandler(httptest.NewRecorder(), httptest.NewRequest("POST", "/", strings.NewReader(body)).WithContext(ctx))
	}()
	var pids [2]int
	for deadline := time.Now().Add(10 * time.Second); pids[1] == 0; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("opencode was not started")
		}
		if data, _ := os.ReadFile(filepath.Join(dir, "pids")); strings.Count(string(data), "\n") == 2 {
			fmt.Sscan(string(data), &pids[0], &pids[1])
		}
	}
	t.Cleanup(func() {
		if !exited(pids[0]) {
			_ = syscall.Kill(-pids[0], syscall.SIGKILL)
			<-left
		}
	})
	cancel()
	select {
	case <-left:
	case <-time.After(5 * time.Second):
		t.Fatal("the turn goes on after the user left")
	}
	for _, pid := range pids {
		for i := 0; i < 300 && !exited(pid); i++ {
			time.Sleep(10 * time.Millisecond)
		}
		if !exited(pid) {
			t.Errorf("process %d is still running", pid)
		}
	}
	release, free := proc.TryAcquireSession("s-left")
	if !free {
		t.Fatal("the session is still taken")
	}
	release()
}

// The platform and the node agent drop a stream after 120 silent seconds, so a
// long build, or a long wait for the turn a fork continues, only survives on
// keepalives. This waits for a real one, about 30 seconds; whatever is silent
// stays so until its keepalive was seen.
func TestSilentOpencodeKeepsTheStreamOpen(t *testing.T) {
	dir := fakeOpencode(t, `here=$(dirname "$0")
prompt=$(cat)
silence() { while [ ! -e "$here/$1" ]; do sleep 0.05; done; }
case "$prompt" in *silent-first*) silence first ;; esac
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"building"}}'
case "$prompt" in *silent-later*) silence later ;; esac
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"built"}}'
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
	withSessionState(t)
	if err := bindings.Set("main", "ses_main"); err != nil {
		t.Fatal(err)
	}
	busy, err := proc.AcquireSession(context.Background(), "main")
	if err != nil {
		t.Fatal(err)
	}
	defer busy()
	speak := map[string]func(){"fork": busy}
	for _, phase := range []string{"first", "later"} {
		speak[phase] = func() { _ = os.WriteFile(filepath.Join(dir, phase), nil, 0600) }
	}
	srv := httptest.NewServer(http.HandlerFunc(chatCompletionsHandler))
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	streams := map[string]chan string{}
	for phase, resume := range speak {
		stream := make(chan string, 1)
		streams[phase] = stream
		body := `{"stream":true,"session_id":"` + phase + `","messages":[{"role":"user","content":"silent-` + phase + `"}]}`
		if phase == "fork" {
			body = strings.Replace(body, `{`, `{"fork_session_id":"main",`, 1)
		}
		go func() {
			var out strings.Builder
			defer func() { stream <- out.String() }()
			req, _ := http.NewRequestWithContext(ctx, "POST", srv.URL, strings.NewReader(body))
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				return
			}
			defer resp.Body.Close()
			for s := bufio.NewScanner(resp.Body); s.Scan(); {
				out.WriteString(s.Text() + "\n")
				if s.Text() == ": keepalive" {
					resume()
				}
			}
		}()
	}
	for phase, stream := range streams {
		body := <-stream
		alive, begun, ended := strings.Index(body, ": keepalive"), strings.Index(body, `"content":"building"`), strings.Index(body, `"content":"built"`)
		if alive < 0 || ended < alive || (phase == "later") != (begun < alive) || !strings.Contains(body, `"finish_reason":"stop"`) {
			t.Errorf("silent %s:\n%s", phase, body)
		}
	}
}
