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
	want := daemonForwards(t, "opencode")
	fakeOpencode(t, "[ \"$1\" = --version ] || exit 2\n")
	useGeneration(t, 2) // 1.x cannot take messages mid-turn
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
	fakeOpencode(t, "exit 1\n")
	rec := httptest.NewRecorder()
	healthHandler(rec, httptest.NewRequest("GET", "/health", nil))
	if rec.Code != 503 || strings.Contains(rec.Body.String(), "capabilities") {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body)
	}
}

// postChat sends a streamed turn through the chat endpoint; done closes once
// the handler has returned.
func postChat(ctx context.Context, body map[string]any) (rec *httptest.ResponseRecorder, done chan struct{}) {
	body["stream"] = true
	raw, _ := json.Marshal(body)
	rec, done = httptest.NewRecorder(), make(chan struct{})
	go func() {
		defer close(done)
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(string(raw))).WithContext(ctx))
	}()
	return rec, done
}

// A run that ignores the interrupt, and a server whose command goes on after
// its stdin was closed, are killed with everything they started. Until then
// the session is held, so its next message would wait forever. Takes the
// driver's own 8 s to collect the usage and 5 s to let the server close.
func TestStuckCLIIsKilledAfterStopAndFreesTheSession(t *testing.T) {
	useGeneration(t, 2)
	withSessionState(t)
	t.Setenv("XDG_DATA_HOME", t.TempDir()) // where the driver looks a session up
	// The first server and the first run get stuck; the ones after them do not.
	dir := fakeOpencode(t, fmt.Sprintf(`dir="$(dirname "$0")"
stuck() { echo $$ > "$dir/$1.new"; mv "$dir/$1.new" "$dir/$1"; }
case "$1" in
serve)
  export FAKE_OPENCODE_DIR="$dir"
  [ -e "$dir/serve.pid" ] && exec %[1]q "$@"
  stuck serve.pid
  %[1]q "$@"
  sleep 300 ;;
run)
  cat > /dev/null
  echo '{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}'
  if [ ! -e "$dir/run.pid" ]; then
    trap '' INT
    stuck run.pid
    sleep 300
  fi
  echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"next answer"}}'
  echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}' ;;
esac
`, os.Args[0]))
	message := map[string]any{"session_id": "client", "messages": []map[string]string{{"role": "user", "content": "hi"}}}
	ctx, stop := context.WithCancel(context.Background())
	_, stopped := postChat(ctx, message)
	nextCtx, giveUp := context.WithCancel(context.Background())
	var answered chan struct{}
	groups := map[string]int{"serve.pid": 0, "run.pid": 0}
	t.Cleanup(func() { // also when the driver failed to: nothing may outlive the test
		stop()
		giveUp()
		for _, group := range groups {
			if group > 0 {
				_ = syscall.Kill(-group, syscall.SIGKILL)
			}
		}
		<-stopped
		if answered != nil {
			<-answered
		}
	})
	for name := range groups {
		for end := time.Now().Add(10 * time.Second); groups[name] == 0; time.Sleep(10 * time.Millisecond) {
			if data, err := os.ReadFile(filepath.Join(dir, name)); err == nil {
				pid := 0
				if _, err := fmt.Sscan(string(data), &pid); err != nil {
					t.Fatal(err)
				}
				groups[name] = pid
			} else if time.Now().After(end) {
				t.Fatalf("no %s: the turn did not get stuck", name)
			}
		}
	}

	stop()
	var next *httptest.ResponseRecorder
	next, answered = postChat(nextCtx, message)
	select {
	case <-stopped:
	case <-time.After(40 * time.Second):
		t.Fatal("the stopped turn still holds its session")
	}
	for name, group := range groups {
		for end := time.Now().Add(10 * time.Second); syscall.Kill(-group, 0) != syscall.ESRCH; time.Sleep(10 * time.Millisecond) {
			if time.Now().After(end) {
				t.Fatalf("%s or its command is still running", name)
			}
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

// What the CLI is really given for a turn: the server in its configuration and
// the token, by name only, in its environment.
func TestWecomPersonalToolsMountOnlyInPrivateWecomChats(t *testing.T) {
	const url, token = "https://wecom.example.com/mcp", "wecom-token"
	for _, c := range []struct {
		platform, chat string
		mounted        bool
	}{
		{"wecom", "single", true}, {"wecom", "cron", true}, {"wecom", "group", false}, {"feishu", "single", false},
	} {
		t.Run(c.platform+"/"+c.chat, func(t *testing.T) {
			withSessionState(t)
			dir := fakeOpencode(t, `dir="$(dirname "$0")"
printf %s "$OPENCODE_CONFIG_CONTENT" > "$dir/config"
printf %s "$COREMAN_WECOM_PERSONAL_TOKEN" > "$dir/token"
cat > /dev/null
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
			_, done := postChat(context.Background(), map[string]any{"session_id": "client", "messages": []map[string]string{{"role": "user", "content": "hi"}},
				"env_vars": map[string]string{"COREMAN_PLATFORM": c.platform, "COREMAN_CHAT_TYPE": c.chat, "COREMAN_WECOM_PERSONAL_URL": url, "COREMAN_WECOM_PERSONAL_TOKEN": token}})
			<-done
			raw, err := os.ReadFile(filepath.Join(dir, "config"))
			if err != nil {
				t.Fatal(err)
			}
			var config turnConfig
			if err := json.Unmarshal(raw, &config); err != nil {
				t.Fatal(err)
			}
			given, _ := os.ReadFile(filepath.Join(dir, "token"))
			server := config.MCP["coreman_wecom_personal"]
			if c.mounted {
				if !server.Enabled || server.URL != url || server.Headers["Authorization"] != "Bearer {env:COREMAN_WECOM_PERSONAL_TOKEN}" || string(given) != token {
					t.Fatalf("server=%+v, token given: %v", server, len(given) > 0)
				}
			} else if server.Enabled || server.URL != disabledURL || len(given) > 0 {
				t.Fatalf("server=%+v, token given: %v", server, len(given) > 0)
			}
		})
	}
}
