package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"syscall"
	"testing"
	"time"
)

// daemonForwards is what the daemon looks for in a driver's /health. It
// passes on nothing else, so a name missing on either side silently turns the
// feature off on the node.
func daemonForwards(t *testing.T, backend string) []string {
	t.Helper()
	const read = `
import ast, json, sys
for node in ast.parse(open(sys.argv[1], encoding="utf-8").read()).body:
    if isinstance(node, ast.Assign) and node.targets[0].id == "DRIVER_CAPABILITIES":
        print(json.dumps(sorted(ast.literal_eval(node.value)[sys.argv[2]])))
`
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 is required to read the daemon's list")
	}
	out, err := exec.Command("python3", "-I", "-c", read, filepath.Join("..", "..", "..", "daemon.py"), backend).Output()
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	if err := json.Unmarshal(out, &names); err != nil || len(names) == 0 {
		t.Fatalf("%v: %s", err, out)
	}
	return names
}

func TestHealthDeclaresEveryCapabilityTheDaemonForwards(t *testing.T) {
	want := daemonForwards(t, "codex")
	fakeCodex(t, "[ \"$1\" = --version ] || exit 2\n")
	rec := httptest.NewRecorder()
	healthHandler(rec, httptest.NewRequest("GET", "/health", nil))
	var health struct{ Capabilities map[string]bool }
	if err := json.Unmarshal(rec.Body.Bytes(), &health); err != nil || rec.Code != 200 {
		t.Fatalf("code=%d err=%v body=%s", rec.Code, err, rec.Body)
	}
	got := []string{}
	for name, on := range health.Capabilities {
		if on {
			got = append(got, name)
		}
	}
	sort.Strings(got)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("declared %v\nthe daemon forwards %v", got, want)
	}
}

func TestHealthFailsWhenTheCLIDoesNotRun(t *testing.T) {
	fakeCodex(t, "exit 1\n")
	rec := httptest.NewRecorder()
	healthHandler(rec, httptest.NewRequest("GET", "/health", nil))
	if rec.Code != 503 || strings.Contains(rec.Body.String(), "capabilities") {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body)
	}
}

// An app-server stuck on a command that ignores both the interrupt and its
// closed stdin is killed with everything it started. Until then the session is
// held, so its next message would wait forever. Takes the driver's own 8 s to
// collect the usage and 5 s to let the process close.
func TestStuckCLIIsKilledAfterStopAndFreesTheSession(t *testing.T) {
	pidFile := filepath.Join(t.TempDir(), "pid")
	withSessionState(t)
	work := fakeCodex(t, appServerStub(resumeAs("fresh-thread"), `
if [ ! -e '`+pidFile+`' ]; then
  `+turnBegun+`echo $$ > '`+pidFile+`.new'; /bin/mv '`+pidFile+`.new' '`+pidFile+`'
  /bin/sleep 300
else
  `+answerOn("fresh-thread", "next answer")+`
fi`))
	send := func(ctx context.Context) (*httptest.ResponseRecorder, chan struct{}) {
		body, _ := json.Marshal(map[string]any{"stream": true, "session_id": "s-stuck", "working_dir": work, "messages": []map[string]string{{"role": "user", "content": "hi"}}})
		rec, done := httptest.NewRecorder(), make(chan struct{})
		go func() {
			defer close(done)
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(string(body))).WithContext(ctx))
		}()
		return rec, done
	}
	ctx, stop := context.WithCancel(context.Background())
	_, stopped := send(ctx)
	nextCtx, giveUp := context.WithCancel(context.Background())
	var answered chan struct{}
	var group int
	t.Cleanup(func() { // also when the driver failed to: nothing may outlive the test
		stop()
		giveUp()
		if group > 0 {
			_ = syscall.Kill(-group, syscall.SIGKILL)
		}
		<-stopped
		if answered != nil {
			<-answered
		}
	})
	waitTurn(t, "s-stuck")
	for end := time.Now().Add(10 * time.Second); group == 0; time.Sleep(10 * time.Millisecond) {
		if data, err := os.ReadFile(pidFile); err == nil {
			if _, err := fmt.Sscan(string(data), &group); err != nil {
				t.Fatal(err)
			}
		} else if time.Now().After(end) {
			t.Fatal("the turn never started its command")
		}
	}

	stop()
	var next *httptest.ResponseRecorder
	next, answered = send(nextCtx)
	select {
	case <-stopped:
	case <-time.After(40 * time.Second):
		t.Fatal("the stopped turn still holds its session")
	}
	for end := time.Now().Add(10 * time.Second); syscall.Kill(-group, 0) != syscall.ESRCH; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the CLI or its command is still running")
		}
	}
	select {
	case <-answered:
	case <-time.After(10 * time.Second):
		t.Fatal("the next message of the session got no answer")
	}
	if body := next.Body.String(); !strings.Contains(body, "next answer") || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatal(body)
	}
}
