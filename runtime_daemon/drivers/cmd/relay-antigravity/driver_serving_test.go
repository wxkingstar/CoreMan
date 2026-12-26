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
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// TestDriverProcess is no test of its own: started again with DRIVER_PROCESS
// set, the test binary is the driver, with the real main and its own signals.
func TestDriverProcess(t *testing.T) {
	if os.Getenv("DRIVER_PROCESS") == "" {
		return
	}
	os.Args = append([]string{"relay-antigravity"}, flag.Args()...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
}

// changeAgy changes one part of the fake CLI that its modes do not vary.
func changeAgy(t *testing.T, old, replacement string) {
	t.Helper()
	script, err := os.ReadFile(agyBinary)
	if err != nil || strings.Count(string(script), old) != 1 {
		t.Fatalf("the fake CLI does not have exactly one %q (%v)", old, err)
	}
	if err := os.WriteFile(agyBinary, []byte(strings.Replace(string(script), old, replacement, 1)), 0700); err != nil {
		t.Fatal(err)
	}
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
	}
}

// driverHome is what the daemon gives a driver on a node; it outlives the
// driver, as a restarted one finds everything where it was.
type driverHome struct {
	*fake
	dir    string // working directory, socket and driver log
	client *http.Client
}

func newDriverHome(t *testing.T, mode string) *driverHome {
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
	h := &driverHome{fake: newFake(t, mode), dir: dir}
	h.client = &http.Client{Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", h.socket())
	}}}
	return h
}

func (h *driverHome) socket() string { return filepath.Join(h.dir, "driver.sock") }

func (h *driverHome) output() string {
	data, _ := os.ReadFile(filepath.Join(h.dir, "driver.log"))
	return string(data)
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
	cmd.Env = append(os.Environ(), "DRIVER_PROCESS=1", "GORACE=atexit_sleep_ms=0", "HOME="+h.dir, "PATH="+filepath.Dir(agyBinary)+":"+os.Getenv("PATH"))
	cmd.Stdout, cmd.Stderr = log, log
	return cmd
}

func (h *driverHome) waitReady() {
	h.t.Helper()
	eventually(h.t, "the driver's socket", func() bool {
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

func (h *driverHome) steer(id string) (int, string) {
	return h.request("POST", "/steer", map[string]string{"session_id": "s1", "steer_id": id, "text": "use B"})
}

// chat streams a turn that a message joins while its tool runs.
func (h *driverHome) chat(steerID string) string {
	h.t.Helper()
	raw, _ := json.Marshal(map[string]any{"model": "antigravity/gemini-4-neon", "stream": true, "session_id": "s1", "messages": user("hi")})
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", "http://runtime/v1/chat/completions", bytes.NewReader(raw))
	resp, err := h.client.Do(req)
	if err != nil {
		h.t.Fatalf("%v\n%s", err, h.output())
	}
	defer resp.Body.Close()
	var out strings.Builder
	sent := false
	for s := bufio.NewScanner(resp.Body); s.Scan(); {
		out.WriteString(s.Text() + "\n")
		if !sent && strings.Contains(s.Text(), "run_command") {
			sent = true
			if code, body := h.steer(steerID); code != http.StatusOK {
				h.t.Errorf("/steer during the turn: %d %s", code, body)
			}
		}
	}
	return out.String()
}

// The driver takes the daemon's arguments, serves everything the daemon asks
// for on its private socket, and finds its sessions again after a restart.
func TestDriverServesTheDaemonOnItsSocket(t *testing.T) {
	h := newDriverHome(t, "steer-tool")
	stop := h.start()
	if code, body := h.request("GET", "/health", nil); code != http.StatusOK || !strings.Contains(body, `"backend":"antigravity"`) {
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
	if code, body := h.request("GET", "/v1/models", nil); code != http.StatusOK || !strings.Contains(body, `"id":"antigravity/gemini-4-neon"`) {
		t.Errorf("/v1/models: %d %s", code, body)
	}
	// An unknown path is a 404 too, but not this one.
	if code, body := h.steer("1"); code != http.StatusNotFound || !strings.Contains(body, "no_active_turn") {
		t.Errorf("/steer: %d %s", code, body)
	}

	first := h.chat("7")
	if got := answer(t, first); got != "first<7>\n\nsecond" {
		t.Fatalf("answer=%q\n%s", got, h.output())
	}
	if code, body := h.request("GET", "/v1/stats", nil); code != http.StatusOK || !strings.Contains(body, "antigravity/gemini-4-neon") {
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
	h.chat("8")
	if created, resumed := h.params("session/new"), h.params("session/resume"); len(created) != 1 || len(resumed) != 1 || resumed[0]["sessionId"] != "aaaaaaaa-0000-4000-8000-000000000001" {
		t.Errorf("the conversation was not picked up again: new %v, resume %v", created, resumed)
	}
	// "-" logs to the output the daemon rotates, not to a file.
	if left, _ := os.ReadDir(filepath.Join(h.dir, "cwd")); len(left) != 0 || !strings.Contains(h.output(), "POST /v1/chat/completions") {
		t.Errorf("working directory: %v, output:\n%s", left, h.output())
	}
}

// Without a daemon nobody can reach the driver any more, so it ends itself.
func TestDriverLeavesWithItsDaemon(t *testing.T) {
	h := newDriverHome(t, "ok")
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
// marks the whole backend as down, and running the CLI each time is too slow.
func TestModelsAreListedForTheDaemon(t *testing.T) {
	dir := t.TempDir()
	old := agyBinary
	agyBinary = filepath.Join(dir, "agy")
	forget := func() { modelCache.at, modelCache.models = time.Time{}, nil }
	forget()
	t.Cleanup(func() { agyBinary = old; forget() })
	cli := func(script string) {
		t.Helper()
		if err := os.WriteFile(agyBinary, []byte("#!/bin/sh\necho \"$@\" >> '"+dir+"/calls.txt'\n"+script), 0700); err != nil {
			t.Fatal(err)
		}
	}
	calls := func() int {
		data, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
		return strings.Count(string(data), "models\n")
	}
	list := func() string {
		t.Helper()
		rec := httptest.NewRecorder()
		modelsHandler(rec, httptest.NewRequest("GET", "/v1/models", nil))
		var models openai.ModelListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &models); err != nil || rec.Code != http.StatusOK || models.Object != "list" {
			t.Fatalf("%d %s", rec.Code, rec.Body)
		}
		var ids []string
		for _, m := range models.Data {
			ids = append(ids, m.ID)
		}
		return strings.Join(ids, ",")
	}

	// Not signed in yet: the known models stand in, and the CLI is asked again.
	// What it printed before it failed is not the account's list.
	cli("printf 'gemini-4-partial-high\\tPartial\\n'\necho 'Authentication required' >&2\nexit 1\n")
	for i := range 2 {
		if got := list(); got != strings.Join(fallbackModels, ",") || calls() != i+1 {
			t.Fatalf("models=%s after %d calls", got, calls())
		}
	}

	cli("printf 'gemini-4-neon-high\\tNeon\\ngemini-4-neon-low\\tNeon\\ngpt-oss-120b-medium\\tOSS\\n'\n")
	want := "antigravity/gemini-4-neon,antigravity/gpt-oss-120b-medium"
	for range 2 {
		if got := list(); got != want || calls() != 3 {
			t.Fatalf("models=%s after %d calls", got, calls())
		}
	}

	// Another account may have signed in ten minutes later.
	cli("printf 'gemini-4-argon-high\\tArgon\\n'\n")
	modelCache.at = time.Now().Add(-10*time.Minute - time.Second)
	if got := list(); got != "antigravity/gemini-4-argon-high" || calls() != 4 {
		t.Fatalf("models=%s after %d calls", got, calls())
	}
}

// Group documents are mounted for a Feishu group, and for a work task wherever
// it runs. Any other turn gets neither the server nor its credential.
func TestFeishuDocsMountInTheConversation(t *testing.T) {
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
			f := newFake(t, "ok")
			changeAgy(t, `os.environ.get("PROBE_VAR")`, `os.environ.get("COREMAN_FEISHU_DOCS_TOKEN")`)
			rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi"), "env_vars": map[string]string{
				"COREMAN_PLATFORM": tc.platform, "COREMAN_CHAT_TYPE": tc.chat, "COREMAN_FEISHU_DOCS_SCOPE": tc.scope,
				"COREMAN_FEISHU_DOCS_URL": "https://docs.example.com/mcp", "COREMAN_FEISHU_DOCS_TOKEN": "docs-token",
			}})
			created := f.params("session/new")
			if len(created) != 1 {
				t.Fatalf("%d conversations: %s", len(created), rec.Body)
			}
			got, _ := json.Marshal(created[0]["mcpServers"])
			want := "[]"
			if tc.mounted {
				want = `[{"headers":[{"name":"Authorization","value":"Bearer docs-token"}],"name":"coreman_feishu_docs","type":"http","url":"https://docs.example.com/mcp"}]`
			}
			if string(got) != want {
				t.Fatalf("mcpServers=%s", got)
			}
			// The credential reaches the CLI's environment in the same turns only.
			if token := f.requests()[0].Probe; (token == "docs-token") != tc.mounted {
				t.Fatalf("token in the environment: %q", token)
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
// old turn down. Two processes on one conversation would garble it.
func TestTurnsOfOneSessionRunOneAfterTheOther(t *testing.T) {
	f := newFake(t, "ok")
	// Leaving is the last thing a process logs.
	changeAgy(t, "\nfor line in sys.stdin:\n", `
import atexit
atexit.register(lambda: (log.write(json.dumps({"msg": {"method": "exit"}}) + "\n"), log.flush()))
for line in sys.stdin:
`)
	begin := func(body io.Reader) (stop context.CancelFunc, wait func() string) {
		ctx, stop := context.WithCancel(context.Background())
		rec, over := httptest.NewRecorder(), make(chan struct{})
		go func() {
			defer close(over)
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", body).WithContext(ctx))
		}()
		t.Cleanup(func() { stop(); <-over })
		return stop, func() string {
			t.Helper()
			select {
			case <-over:
				return rec.Body.String()
			case <-time.After(15 * time.Second):
				t.Fatal("the turn did not end")
				return ""
			}
		}
	}
	work := t.TempDir()
	request := func(session, mode string) *bytes.Reader {
		raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": session, "working_dir": work, "messages": user("hi"),
			"env_vars": map[string]string{"FAKE_MODE": mode}})
		return bytes.NewReader(raw)
	}
	// steps lists the starts, prompts, stops and exits in the order they happened.
	steps := func() string {
		var out []string
		for _, r := range f.requests() {
			switch r.Msg.Method {
			case "initialize", "session/prompt", "session/cancel", "exit":
				out = append(out, r.Msg.Method)
			}
		}
		return strings.Join(out, " ")
	}

	stopFirst, first := begin(request("s-queue", "cancel"))
	eventually(t, "the first turn", func() bool { return steps() == "initialize session/prompt" })
	body := &arrival{Reader: request("s-queue", "ok"), read: make(chan struct{})}
	_, second := begin(body)
	<-body.read

	// Another conversation is not held up, and its whole turn is time enough for
	// the waiting one to start if nothing held it back.
	_, other := begin(request("s-other", "ok"))
	if got := summarize(t, other()); got.finish != "stop" {
		t.Fatalf("%+v", got)
	}
	before := "initialize session/prompt initialize session/prompt exit"
	if got := steps(); got != before {
		t.Fatalf("steps=%s", got)
	}
	stopFirst()
	first()
	if got := summarize(t, second()); got.finish != "stop" || !strings.HasSuffix(got.text, "contains a.txt.") {
		t.Fatalf("%+v", got)
	}
	if got := steps(); got != before+" session/cancel exit initialize session/prompt exit" {
		t.Fatalf("steps=%s", got)
	}
	if resumed := f.params("session/resume"); len(resumed) != 1 {
		t.Fatalf("the next turn continues the stopped one's conversation: %v", resumed)
	}
}

// A tool that writes a whole file carries it in its arguments. The stream must
// stay small enough for the reverse channel and the conversation record.
func TestLargeToolItemsAreCutInTheStream(t *testing.T) {
	for name, rawOutput := range map[string]string{
		"text": `{"output": "~" * 100000, "exit_code": 0}`, "another shape": `{"matches": "~" * 100000}`,
	} {
		t.Run(name, func(t *testing.T) { largeToolItemsAreCut(t, rawOutput) })
	}
}

func largeToolItemsAreCut(t *testing.T, rawOutput string) {
	t.Helper()
	newFake(t, "ok")
	changeAgy(t, `"rawInput": {"CommandLine": "ls", "toolSummary": "List the files"}}`,
		`"rawInput": {"CommandLine": "ls", "toolSummary": "Write the report", "content": "x" * 100000}}`)
	changeAgy(t, `rawOutput={"output": "a.txt\n", "exit_code": 0}`, `rawOutput=`+rawOutput)
	rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	s := summarize(t, rec.Body.String())
	if s.finish != "stop" || len(s.tools) != 1 || s.tools[0].Summary != "Write the report" {
		t.Fatalf("finish=%q tools=%d", s.finish, len(s.tools))
	}
	var arguments struct {
		Truncated bool
		Preview   string
	}
	raw := s.tools[0].Function.Arguments
	if err := json.Unmarshal([]byte(raw), &arguments); err != nil || !arguments.Truncated || !strings.Contains(arguments.Preview, `"CommandLine"`) || len(raw) > 3000 {
		t.Errorf("%d bytes of arguments (%v): %.200s", len(raw), err, raw)
	}
	if n := strings.Count(s.thinking, "~"); n < 1000 || n > toolArgsMax {
		t.Errorf("%d bytes of output are shown", n)
	}
}

// A failed tool may come without any output; the steps still say that it failed.
func TestFailedToolWithoutOutputIsShownAsFailed(t *testing.T) {
	newFake(t, "ok")
	changeAgy(t, `sessionUpdate="tool_call_update", status="completed", rawOutput={"output": "a.txt\n", "exit_code": 0},
                         content=[{"type": "content", "content": {"type": "text", "text": "a.txt\n"}}]))`,
		`sessionUpdate="tool_call_update", status="failed"))`)
	rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	if s := summarize(t, rec.Body.String()); s.finish != "stop" || !strings.Contains(s.thinking, "工具结果 · run_command\nerror\n") {
		t.Fatalf("finish=%q thinking=%q", s.finish, s.thinking)
	}
}
