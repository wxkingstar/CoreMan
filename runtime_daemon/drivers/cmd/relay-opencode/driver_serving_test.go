package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// installedGeneration asks the CLI for its version; TestMain replaces that for
// the other tests.
var installedGeneration = detectGeneration

// TestDriverProcess is no test of its own: started again with DRIVER_PROCESS
// set, the test binary is the driver, with the real main and its own signals.
func TestDriverProcess(t *testing.T) {
	if os.Getenv("DRIVER_PROCESS") == "" {
		return
	}
	detectGeneration = installedGeneration
	os.Args = append([]string{"relay-opencode"}, flag.Args()...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
}

// driverHome is what the daemon gives a driver on a node; it outlives the
// driver, as a restarted one finds everything where it was.
type driverHome struct {
	t        *testing.T
	dir, bin string // working directory, socket and driver log; the fake CLI
	client   *http.Client
}

// newDriverHome installs an opencode 2.x that signs in to a plan and answers a
// turn with "one", waits for a message, and answers that with "two".
func newDriverHome(t *testing.T) *driverHome {
	t.Helper()
	// t.TempDir is too long for a socket's path on macOS.
	dir, err := os.MkdirTemp("", "cm-drv-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	if err := os.Mkdir(filepath.Join(dir, "cwd"), 0700); err != nil {
		t.Fatal(err)
	}
	h := &driverHome{t: t, dir: dir}
	h.bin = fakeOpencode(t, fmt.Sprintf(`echo "$@" >> "$(dirname "$0")/calls.txt"
case "$1" in
  --version) echo 2.4.0; exit 0 ;;
  models) echo opencode-go/example-model; exit 0 ;;
esac
FAKE_OPENCODE_DIR="$(dirname "$0")" FAKE_OPENCODE_SCENARIO=steered exec %q "$@"
`, os.Args[0]))
	h.client = &http.Client{Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", h.socket())
	}}}
	return h
}

func (h *driverHome) socket() string { return filepath.Join(h.dir, "driver.sock") }

func (h *driverHome) read(path ...string) string {
	data, _ := os.ReadFile(filepath.Join(path...))
	return string(data)
}

func (h *driverHome) output() string { return h.read(h.dir, "driver.log") }

func (h *driverHome) eventually(what string, ok func() bool) {
	h.t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			h.t.Fatalf("timed out waiting for %s:\n%s", what, h.output())
		}
	}
}

// command is the driver as the daemon starts it (Daemon._start_driver), minus
// --parent-pid.
func (h *driverHome) command() *exec.Cmd {
	h.t.Helper()
	log, err := os.OpenFile(filepath.Join(h.dir, "driver.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		h.t.Fatal(err)
	}
	h.t.Cleanup(func() { log.Close() })
	cmd := exec.Command(os.Args[0], "-test.run=^TestDriverProcess$", "-test.timeout=60s", "--",
		"--socket", h.socket(), "--sessions-dir", filepath.Join(h.dir, "sessions"), "--log-file", "-")
	cmd.Dir = filepath.Join(h.dir, "cwd")
	// Under -race a process otherwise waits a second before it exits.
	cmd.Env = []string{"DRIVER_PROCESS=1", "GORACE=atexit_sleep_ms=0", "HOME=" + h.dir, "TMPDIR=" + h.dir, "PATH=" + h.bin + ":/bin:/usr/bin"}
	cmd.Stdout, cmd.Stderr = log, log
	return cmd
}

func (h *driverHome) waitReady() {
	h.t.Helper()
	h.eventually("the driver's socket", func() bool {
		conn, err := net.Dial("unix", h.socket())
		if err == nil {
			conn.Close()
		}
		return err == nil
	})
}

// start runs the driver for this process and returns once it answers. stop ends
// it the way the daemon does; it must exit cleanly.
func (h *driverHome) start() (stop func()) {
	h.t.Helper()
	cmd := h.command()
	cmd.Args = append(cmd.Args, "--parent-pid", fmt.Sprint(os.Getpid()))
	if err := cmd.Start(); err != nil {
		h.t.Fatal(err)
	}
	ended := make(chan error, 1)
	over := make(chan struct{})
	go func() { ended <- cmd.Wait(); close(over) }()
	h.t.Cleanup(func() { _ = cmd.Process.Kill(); <-over })
	h.waitReady()
	return func() {
		h.t.Helper()
		if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
			h.t.Fatal(err)
		}
		select {
		case err := <-ended:
			if err != nil {
				h.t.Fatalf("exit: %v\n%s", err, h.output())
			}
		case <-time.After(10 * time.Second):
			h.t.Fatalf("the driver did not exit:\n%s", h.output())
		}
	}
}

func (h *driverHome) request(method, path string, body any) (int, string) {
	h.t.Helper()
	raw, _ := json.Marshal(body)
	req, err := http.NewRequest(method, "http://runtime"+path, bytes.NewReader(raw))
	if err != nil {
		h.t.Fatal(err)
	}
	resp, err := h.client.Do(req)
	if err != nil {
		h.t.Fatalf("%s %s: %v\n%s", method, path, err, h.output())
	}
	defer resp.Body.Close()
	answer, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(answer)
}

// chat streams a turn, calling during once its first text is out.
func (h *driverHome) chat(session, text string, during func()) string {
	h.t.Helper()
	raw, _ := json.Marshal(turnBody(session, text))
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", "http://runtime/v1/chat/completions", bytes.NewReader(raw))
	resp, err := h.client.Do(req)
	if err != nil {
		h.t.Fatalf("%v\n%s", err, h.output())
	}
	defer resp.Body.Close()
	var out strings.Builder
	for s := bufio.NewScanner(resp.Body); s.Scan(); {
		out.WriteString(s.Text() + "\n")
		if during != nil && strings.Contains(s.Text(), `"content":"one"`) {
			during()
			during = nil
		}
	}
	return out.String()
}

func turnBody(session, text string) map[string]any {
	return map[string]any{"model": "opencode/opencode-go/example-model", "stream": true, "session_id": session,
		"messages": []map[string]string{{"role": "user", "content": text}}}
}

// The driver takes the daemon's arguments, serves everything the daemon asks
// for on its private socket, and finds its sessions again after a restart.
func TestDriverServesTheDaemonOnItsSocket(t *testing.T) {
	h := newDriverHome(t)
	stop := h.start()
	if code, body := h.request("GET", "/health", nil); code != http.StatusOK || !strings.Contains(body, `"backend":"opencode"`) {
		t.Errorf("/health: %d %s", code, body)
	}
	// The platform sends group documents and messages for a running turn only to
	// a node whose driver says that it takes them.
	_, health := h.request("GET", "/health", nil)
	for _, capability := range []string{"feishu_group_docs_v1", "feishu_work_docs_v1", "turn_steer_v1", "turn_steer_media_v1"} {
		if !strings.Contains(health, `"`+capability+`":true`) {
			t.Errorf("%s is not declared: %s", capability, health)
		}
	}
	// Answering shows that the driver is done setting its socket up.
	if info, err := os.Stat(h.socket()); err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("socket: %v %v", info, err)
	}
	if code, body := h.request("GET", "/v1/models", nil); code != http.StatusOK || !strings.Contains(body, `"id":"opencode/opencode-go/example-model"`) {
		t.Errorf("/v1/models: %d %s", code, body)
	}
	steer := func() (int, string) {
		return h.request("POST", "/steer", map[string]string{"session_id": "s1", "steer_id": "7", "text": "use B"})
	}
	// An unknown path is a 404 too, but not this one.
	if code, body := steer(); code != http.StatusNotFound || !strings.Contains(body, "no_active_turn") {
		t.Errorf("/steer: %d %s", code, body)
	}

	addMessage := func() {
		if code, body := steer(); code != http.StatusOK {
			t.Errorf("/steer during the turn: %d %s", code, body)
		}
	}
	first := h.chat("s1", "hi", addMessage)
	if !strings.Contains(first, `"x_runtime":{"steered":"7"}`) || !strings.Contains(first, `"content":"two"`) || !strings.Contains(first, `"finish_reason":"stop"`) {
		t.Fatalf("%s\n%s", first, h.output())
	}
	if code, body := h.request("GET", "/v1/stats", nil); code != http.StatusOK || !strings.Contains(body, "opencode/opencode-go/example-model") {
		t.Errorf("/v1/stats: %d %s", code, body)
	}
	if code, body := h.request("GET", "/sessions", nil); code != http.StatusOK || !strings.Contains(body, `"session_id":"s1"`) {
		t.Errorf("/sessions: %d %s", code, body)
	}
	if code, body := h.request("GET", "/session/s1", nil); code != http.StatusOK || !strings.Contains(body, "<html") {
		t.Errorf("/session/s1: %d %.200s", code, body)
	}
	stop()

	h.start()
	h.chat("s1", "again", addMessage)
	var runs []string
	for _, call := range strings.Split(h.read(h.bin, "calls.txt"), "\n") {
		if strings.HasPrefix(call, "run ") {
			runs = append(runs, call)
		}
	}
	if len(runs) != 2 || strings.Contains(runs[0], "--session") || !strings.Contains(runs[1], "--session ses_a") {
		t.Errorf("the conversation was not picked up again: %q", runs)
	}
	// "-" logs to the output the daemon rotates, not to a file.
	if left, _ := os.ReadDir(filepath.Join(h.dir, "cwd")); len(left) != 0 || !strings.Contains(h.output(), "POST /v1/chat/completions") {
		t.Errorf("working directory: %v, output:\n%s", left, h.output())
	}
}

// Without a daemon nobody can reach the driver any more, so it ends itself.
func TestDriverLeavesWithItsDaemon(t *testing.T) {
	h := newDriverHome(t)
	alive, held, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer alive.Close()
	driver := h.command()
	daemon := exec.Command("/bin/sh", append([]string{"-c", `"$0" "$@" --parent-pid $$ & wait`}, driver.Args...)...)
	daemon.Dir, daemon.Env, daemon.Stdout, daemon.Stderr = driver.Dir, driver.Env, driver.Stdout, driver.Stderr
	daemon.ExtraFiles = []*os.File{held} // open for as long as the driver lives
	daemon.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := daemon.Start(); err != nil {
		t.Fatal(err)
	}
	held.Close()
	defer syscall.Kill(-daemon.Process.Pid, syscall.SIGKILL) //nolint:errcheck
	h.waitReady()

	_ = daemon.Process.Kill()
	_ = daemon.Wait()
	gone := make(chan struct{})
	go func() { _, _ = io.ReadAll(alive); close(gone) }()
	select {
	case <-gone:
	case <-time.After(10 * time.Second):
		t.Fatalf("the driver stayed:\n%s", h.output())
	}
}

// The daemon reads this list with every heartbeat: an answer it cannot read
// marks the whole backend as down.
func TestModelsAreListedForTheDaemon(t *testing.T) {
	resetModels(t)
	fakeOpencode(t, "printf 'opencode-go/b\\nopencode/built-in\\nopencode-go/a\\n'\n")
	rec := httptest.NewRecorder()
	modelsHandler(rec, httptest.NewRequest("GET", "/v1/models", nil))
	var list openai.ModelListResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil || rec.Code != http.StatusOK {
		t.Fatalf("%d %s", rec.Code, rec.Body)
	}
	if list.Object != "list" || len(list.Data) != 2 || list.Data[0].ID != "opencode/opencode-go/a" || list.Data[1].ID != "opencode/opencode-go/b" {
		t.Fatalf("models=%+v", list)
	}
}

// Group documents are mounted for a Feishu group, and for a work task wherever
// it runs. Any other turn gets neither the server nor its credential.
func TestFeishuDocsMountInTheTurn(t *testing.T) {
	for name, tc := range map[string]struct {
		platform, chat, scope string
		mounted               bool
	}{
		"feishu group":  {"feishu", "group", "", true},
		"private chat":  {"feishu", "single", "", false},
		"private work":  {"feishu", "single", "work", true},
		"another group": {"wecom", "group", "", false},
	} {
		t.Run(name, func(t *testing.T) {
			dir := fakeOpencode(t, `/bin/cat >/dev/null
printf '%s' "$OPENCODE_CONFIG_CONTENT" > "$(dirname "$0")/config.json"
printf '%s' "$COREMAN_FEISHU_DOCS_TOKEN" > "$(dirname "$0")/token.txt"
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"ok"}}'
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
			withSessionState(t)
			body := turnBody("s1", "hi")
			body["env_vars"] = map[string]string{
				"COREMAN_PLATFORM": tc.platform, "COREMAN_CHAT_TYPE": tc.chat, "COREMAN_FEISHU_DOCS_SCOPE": tc.scope,
				"COREMAN_FEISHU_DOCS_URL": "https://docs.example.com/mcp", "COREMAN_FEISHU_DOCS_TOKEN": "docs-token",
			}
			raw, _ := json.Marshal(body)
			rec := httptest.NewRecorder()
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(raw)))
			if !strings.Contains(rec.Body.String(), `"content":"ok"`) {
				t.Fatal(rec.Body)
			}
			config, _ := os.ReadFile(filepath.Join(dir, "config.json"))
			token, _ := os.ReadFile(filepath.Join(dir, "token.txt"))
			var cfg turnConfig
			if err := json.Unmarshal(config, &cfg); err != nil {
				t.Fatal(err)
			}
			server := cfg.MCP["coreman_feishu_docs"]
			if !tc.mounted {
				if server.Enabled || server.URL != disabledURL || len(token) != 0 {
					t.Fatalf("server %+v, token handed over: %v", server, len(token) != 0)
				}
				return
			}
			// opencode fills in the variable from its own environment.
			authorization := strings.ReplaceAll(server.Headers["Authorization"], "{env:COREMAN_FEISHU_DOCS_TOKEN}", string(token))
			if !server.Enabled || server.URL != "https://docs.example.com/mcp" || authorization != "Bearer docs-token" {
				t.Fatalf("server %+v", server)
			}
			if bytes.Contains(config, []byte("docs-token")) {
				t.Fatal("the token itself is in the configuration")
			}
		})
	}
}

// arrival is a request body that tells when the handler has read all of it.
type arrival struct {
	io.Reader
	read chan struct{}
}

func (a *arrival) Read(p []byte) (int, error) {
	n, err := a.Reader.Read(p)
	if err == io.EOF {
		select {
		case <-a.read:
		default:
			close(a.read)
		}
	}
	return n, err
}

// A message sent right after a stop arrives while the driver still winds the
// old turn down. Two processes on one session would garble the conversation.
func TestTurnsOfOneSessionRunOneAfterTheOther(t *testing.T) {
	// Started as a background job the tests ignore SIGINT, and so would the fake
	// CLI: a shell cannot trap a signal that was ignored when it started.
	interrupts := make(chan os.Signal, 1)
	signal.Notify(interrupts, syscall.SIGINT)
	defer signal.Stop(interrupts)
	dir := fakeOpencode(t, `log="$(dirname "$0")/turns.txt"
prompt=$(/bin/cat)
say() { echo '{"type":"text","sessionID":"ses_'"$1"'","part":{"type":"text","text":"'"$2"'"}}'; }
case "$prompt" in
*WAIT*)
  # A shell can lose an INT that arrives as its foreground command ends.
  /bin/sleep 30 >/dev/null 2>&1 &
  trap 'kill $!; echo "wait ended" >> "$log"; exit 130' INT
  echo "wait started $*" >> "$log"
  say a working
  wait ;;
*other*) name=other; session=b ;;
*) name=next; session=a ;;
esac
echo "$name started $*" >> "$log"
say "$session" ok
echo '{"type":"step_finish","sessionID":"ses_'"$session"'","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
	withSessionState(t)
	type running struct {
		stop context.CancelFunc
		wait func() string
	}
	begin := func(body io.Reader) running {
		ctx, stop := context.WithCancel(context.Background())
		rec, over := httptest.NewRecorder(), make(chan struct{})
		go func() {
			defer close(over)
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", body).WithContext(ctx))
		}()
		t.Cleanup(func() { stop(); <-over })
		return running{stop, func() string {
			t.Helper()
			select {
			case <-over:
				return rec.Body.String()
			case <-time.After(6 * time.Second): // a turn that ignores the stop is killed after 8
				t.Fatal("the turn did not end")
				return ""
			}
		}}
	}
	request := func(session, text string) *bytes.Reader {
		raw, _ := json.Marshal(turnBody(session, text))
		return bytes.NewReader(raw)
	}
	turns := func() []string {
		data, _ := os.ReadFile(filepath.Join(dir, "turns.txt"))
		return strings.Split(strings.TrimSpace(string(data)), "\n")
	}

	first := begin(request("s-queue", "WAIT"))
	// Bound once the driver has taken in the first output; leaving before that
	// kills the CLI outright.
	for deadline := time.Now().Add(10 * time.Second); bindings.Get("s-queue") == ""; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the first turn did not start")
		}
	}
	body := &arrival{Reader: request("s-queue", "next"), read: make(chan struct{})}
	second := begin(body)
	<-body.read

	// Another conversation is not held up, and its whole turn is time enough for
	// the waiting one to start if nothing held it back.
	if other := begin(request("s-other", "other")).wait(); !strings.Contains(other, `"content":"ok"`) {
		t.Fatal(other)
	}
	if got := turns(); len(got) != 2 || !strings.HasPrefix(got[1], "other started") {
		t.Fatalf("turns=%q", got)
	}
	first.stop()
	first.wait()
	if answer := second.wait(); !strings.Contains(answer, `"content":"ok"`) {
		t.Fatal(answer)
	}
	got := turns()
	if len(got) != 4 || got[2] != "wait ended" || !strings.HasPrefix(got[3], "next started") {
		t.Fatalf("turns=%q", got)
	}
	if !strings.Contains(got[3], "--session ses_a") {
		t.Fatalf("the next turn continues the stopped one's session: %q", got[3])
	}
}
