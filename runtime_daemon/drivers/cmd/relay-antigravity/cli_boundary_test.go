package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

// hookedAgy is newFake with Python that runs before the fake answers a
// message; `continue` in it replaces the ordinary answer. It is indented by
// four spaces and has the fake's names (method, p, ok, err, update).
func hookedAgy(t *testing.T, hook string) *fake {
	t.Helper()
	f := newFake(t, "ok")
	const answers = "    if method == \"initialize\":\n"
	if strings.Count(fakeAgy, answers) != 1 {
		t.Fatal("the fake CLI no longer has the line the hook goes before")
	}
	script := strings.Replace(fakeAgy, answers, hook+"\n"+answers, 1)
	if err := os.WriteFile(agyBinary, []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	return f
}

// postWatched is post for a request that is watched while it runs; done
// closes once the handler has returned.
func postWatched(ctx context.Context, body map[string]any) (rec *liveRecorder, done chan struct{}) {
	data, _ := json.Marshal(body)
	rec = &liveRecorder{ResponseRecorder: httptest.NewRecorder()}
	done = make(chan struct{})
	go func() {
		defer close(done)
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(data)).WithContext(ctx))
	}()
	return rec, done
}

// soon waits for something another process or goroutine does.
func soon(t *testing.T, what string, happened func() bool) {
	t.Helper()
	for end := time.Now().Add(10 * time.Second); !happened(); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("%s: not within 10s", what)
		}
	}
}

func onDisk(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

// cliEnv runs a turn and returns the variables the CLI process really had,
// limited to the platform's and the CLI's own.
func cliEnv(t *testing.T, vars map[string]string) map[string]string {
	t.Helper()
	f := hookedAgy(t, `    if method == "initialize":
        with open(os.environ["FAKE_LOG"] + ".env", "w") as dump:
            json.dump({k: v for k, v in os.environ.items() if k.startswith(("COREMAN_", "AGY_CLI_"))}, dump)`)
	post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "env_vars": vars, "messages": user("hi")})
	data, err := os.ReadFile(f.log + ".env")
	if err != nil {
		t.Fatal(err)
	}
	var env map[string]string
	if err := json.Unmarshal(data, &env); err != nil {
		t.Fatal(err)
	}
	return env
}

// personalVars is a turn that brings every platform credential a CLI could be
// given, whether or not the chat may use it.
func personalVars(platform, chat string) map[string]string {
	vars := map[string]string{"COREMAN_PLATFORM": platform, "COREMAN_CHAT_TYPE": chat}
	for _, name := range []string{"COREMAN_FEISHU_PERSONAL", "COREMAN_WECOM_PERSONAL", "COREMAN_FEISHU_DOCS"} {
		vars[name+"_URL"], vars[name+"_TOKEN"] = "https://mcp.example.com/"+name, "turn-token"
	}
	return vars
}

// Every command the CLI starts can read its environment, so it holds only the
// credentials of the servers this turn mounts.
func TestCLIGetsOnlyTheCredentialsOfMountedServers(t *testing.T) {
	for _, name := range []string{"COREMAN_COLLABORATION_TOKEN", "COREMAN_BOT_HELP_TOKEN", "COREMAN_FEISHU_PERSONAL_TOKEN", "COREMAN_FEISHU_DOCS_TOKEN",
		"COREMAN_WECOM_PERSONAL_TOKEN", "COREMAN_SYSTEMS_MCP_TOKEN", "COREMAN_SYSTEM_MCPS"} {
		t.Setenv(name, "left over in the driver")
	}
	for _, c := range []struct{ platform, chat, mounted string }{
		{"feishu", "group", "COREMAN_FEISHU_DOCS"},
		{"feishu", "single", "COREMAN_FEISHU_PERSONAL"},
		{"wecom", "single", "COREMAN_WECOM_PERSONAL"},
		{"wecom", "group", ""},
	} {
		t.Run(c.platform+"/"+c.chat, func(t *testing.T) {
			want := map[string]string{"COREMAN_PLATFORM": c.platform, "COREMAN_CHAT_TYPE": c.chat}
			if c.mounted != "" {
				want[c.mounted+"_URL"], want[c.mounted+"_TOKEN"] = "https://mcp.example.com/"+c.mounted, "turn-token"
			}
			got := map[string]string{}
			for name, value := range cliEnv(t, personalVars(c.platform, c.chat)) {
				if strings.HasPrefix(name, "COREMAN_") {
					got[name] = value
				}
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("the CLI has %v, want %v", got, want)
			}
		})
	}
}

// Seats are switched by swapping the token file, which only works while the
// CLI keeps its token there; and the node decides when the CLI is upgraded.
func TestCLIAccountSettingsCannotBeChangedByTheBot(t *testing.T) {
	names := []string{"AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "AGY_CLI_DISABLE_AUTO_UPDATE"}
	vars := map[string]string{}
	for _, name := range names {
		t.Setenv(name, "false")
		vars[name] = "false"
	}
	env := cliEnv(t, vars)
	for _, name := range names {
		if env[name] != "true" {
			t.Errorf("%s=%q for the CLI", name, env[name])
		}
	}
}

// capturedRelayLog collects the driver's log until the test ends.
func capturedRelayLog(t *testing.T) func() string {
	t.Helper()
	logged := &relayLogBuffer{}
	old := log.Writer()
	log.SetOutput(logged)
	t.Cleanup(func() { log.SetOutput(old) })
	return logged.String
}

type relayLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *relayLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *relayLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestCLIErrorOutputIsLoggedWithoutTokensOrPrivateContent(t *testing.T) {
	hook := `    if method == "session/prompt":
        sys.stderr.write("server refused tok-collab for the birthday plan\n"); sys.stderr.flush()`
	for _, c := range []struct {
		platform, chat, debug string
		private               bool
	}{
		{"feishu", "group", "1", false}, {"feishu", "single", "1", true}, {"wecom", "single", "1", true}, {"feishu", "cron", "1", true}, {"feishu", "single", "0", true},
	} {
		t.Run(c.platform+"/"+c.chat+"/debug="+c.debug, func(t *testing.T) {
			t.Setenv("RELAY_DEBUG", c.debug) // decides nothing about private content
			hookedAgy(t, hook)
			vars := personalVars(c.platform, c.chat)
			vars["COREMAN_COLLABORATION_URL"], vars["COREMAN_COLLABORATION_TOKEN"] = "https://c.example.com/mcp", "tok-collab"
			logged := capturedRelayLog(t)
			post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "env_vars": vars, "messages": user("hi")})
			got := logged()
			if strings.Contains(got, "tok-collab") {
				t.Fatalf("the token is in the log:\n%s", got)
			}
			if !strings.Contains(got, "agy stderr: ") {
				t.Fatalf("the CLI's error output left no trace:\n%s", got)
			}
			if c.private == strings.Contains(got, "birthday plan") {
				t.Fatalf("private=%v:\n%s", c.private, got)
			}
			if !c.private && !strings.Contains(got, "server refused [REDACTED] for the birthday plan") {
				t.Fatalf("the line should be kept apart from the token:\n%s", got)
			}
		})
	}
}

// What is kept out of the log is still told to the person who asked, without
// the token.
func TestCLIErrorOutputExplainsAFailureToTheUser(t *testing.T) {
	hookedAgy(t, `    if method == "session/prompt":
        sys.stderr.write("mail server refused turn-token\n"); sys.stderr.flush()
        sys.exit(3)`)
	rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "env_vars": personalVars("feishu", "single"), "messages": user("hi")})
	if s := summarize(t, rec.Body.String()); s.finish != "error" || !strings.Contains(s.text, "mail server refused [REDACTED]") {
		t.Fatalf("%+v", s)
	}
}

func TestWecomPersonalToolsMountOnlyInPrivateWecomChats(t *testing.T) {
	const url, token = "https://wecom.example.com/mcp", "wecom-token"
	for _, c := range []struct {
		platform, chat string
		mounted        bool
	}{
		{"wecom", "single", true}, {"wecom", "cron", true}, {"wecom", "group", false}, {"feishu", "single", false},
	} {
		t.Run(c.platform+"/"+c.chat, func(t *testing.T) {
			f := newFake(t, "ok")
			post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi"), "env_vars": map[string]string{
				"COREMAN_PLATFORM": c.platform, "COREMAN_CHAT_TYPE": c.chat, "COREMAN_WECOM_PERSONAL_URL": url, "COREMAN_WECOM_PERSONAL_TOKEN": token}})
			want := []any{}
			if c.mounted {
				want = append(want, map[string]any{"type": "http", "name": "coreman_wecom_personal", "url": url,
					"headers": []any{map[string]any{"name": "Authorization", "value": "Bearer " + token}}})
			}
			if got := f.params("session/new")[0]["mcpServers"]; !reflect.DeepEqual(got, want) {
				t.Fatalf("mcpServers=%v, want %v", got, want)
			}
		})
	}
}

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
	want := daemonForwards(t, "antigravity")
	newFake(t, "ok")
	if err := os.WriteFile(agyBinary, []byte("#!/bin/sh\n[ \"$1\" = --version ] || exit 2\n"), 0700); err != nil {
		t.Fatal(err)
	}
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
	newFake(t, "ok")
	if err := os.WriteFile(agyBinary, []byte("#!/bin/sh\nexit 1\n"), 0700); err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	healthHandler(rec, httptest.NewRequest("GET", "/health", nil))
	if rec.Code != 503 || strings.Contains(rec.Body.String(), "capabilities") {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body)
	}
}

// A CLI stuck on a command that ignores both the cancel and its closed stdin
// is killed with everything it started. Until then the session is held, so
// its next message would wait forever. Takes the driver's own 8 s and 3 s.
func TestStuckCLIIsKilledAfterStopAndFreesTheSession(t *testing.T) {
	pidFile := filepath.Join(t.TempDir(), "pid")
	f := hookedAgy(t, fmt.Sprintf(`    if method == "session/prompt" and not os.path.exists(%[1]q):
        import subprocess
        with open(%[1]q + ".new", "w") as out_pid:
            out_pid.write(str(os.getpid()))
        os.rename(%[1]q + ".new", %[1]q)
        subprocess.call(["sleep", "300"])`, pidFile))
	body := map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")}
	ctx, stop := context.WithCancel(context.Background())
	_, stopped := postWatched(ctx, body)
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
	soon(t, "the turn starts its command", func() bool { return onDisk(pidFile) })
	data, _ := os.ReadFile(pidFile)
	if _, err := fmt.Sscan(string(data), &group); err != nil {
		t.Fatal(err)
	}

	stop()
	var next *liveRecorder
	next, answered = postWatched(nextCtx, body)
	select {
	case <-stopped:
	case <-time.After(30 * time.Second):
		t.Fatal("the stopped turn still holds its session")
	}
	soon(t, "the CLI and its command are gone", func() bool { return syscall.Kill(-group, 0) == syscall.ESRCH })
	select {
	case <-answered:
	case <-time.After(10 * time.Second):
		t.Fatal("the next message of the session got no answer")
	}
	if s := summarize(t, next.body()); s.finish != "stop" || !strings.HasSuffix(s.text, "contains a.txt.") {
		t.Fatalf("%+v", s)
	}
	if len(f.params("session/cancel")) != 0 {
		t.Fatal("the fake CLI was not stuck")
	}
}
