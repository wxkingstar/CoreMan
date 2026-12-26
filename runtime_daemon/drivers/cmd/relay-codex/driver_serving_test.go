package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// TestDriverProcess is no test of its own: started again with DRIVER_PROCESS
// set, the test binary is the driver, with the real main and its own signals.
func TestDriverProcess(t *testing.T) {
	if os.Getenv("DRIVER_PROCESS") == "" {
		return
	}
	// Whether an idle codex is kept must not depend on this machine's memory.
	trimAfterTurn = func() {}
	os.Args = append([]string{"relay-codex"}, flag.Args()...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
}

// driverHome is what the daemon gives a driver on a node; it outlives the
// driver, as a restarted one finds everything where it was.
type driverHome struct {
	*codexCLI
	dir    string // working directory, socket and driver log
	client *http.Client
}

func newDriverHome(t *testing.T, stub string) *driverHome {
	t.Helper()
	// t.TempDir is too long for a socket's path on macOS.
	dir, err := os.MkdirTemp("", "cm-drv-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	h := &driverHome{codexCLI: newCodexCLI(t, stub), dir: dir}
	rollouts := filepath.Join(dir, "codex-home", "sessions", "2026", "01", "02")
	for _, d := range []string{rollouts, filepath.Join(dir, "cwd")} {
		if err := os.MkdirAll(d, 0700); err != nil {
			t.Fatal(err)
		}
	}
	// A process is kept only for a thread that has its record.
	if err := os.WriteFile(filepath.Join(rollouts, "rollout-x-fresh-thread.jsonl"), []byte("{}\n"), 0600); err != nil {
		t.Fatal(err)
	}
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
func (h *driverHome) command(extra ...string) *exec.Cmd {
	h.t.Helper()
	log, err := os.OpenFile(filepath.Join(h.dir, "driver.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		h.t.Fatal(err)
	}
	h.t.Cleanup(func() { log.Close() })
	cmd := exec.Command(os.Args[0], append([]string{"-test.run=^TestDriverProcess$", "-test.timeout=60s", "--",
		"--socket", h.socket(), "--sessions-dir", filepath.Join(h.dir, "sessions"), "--log-file", "-"}, extra...)...)
	cmd.Dir = filepath.Join(h.dir, "cwd")
	// Under -race a process otherwise waits a second before it exits.
	cmd.Env = []string{"DRIVER_PROCESS=1", "GORACE=atexit_sleep_ms=0", "APPLOG=" + h.log, "HOME=" + h.dir, "TMPDIR=" + h.dir,
		"CODEX_HOME=" + filepath.Join(h.dir, "codex-home"), "PATH=" + h.codexCLI.dir + ":/bin:/usr/bin"}
	cmd.Stdout, cmd.Stderr = log, log
	return cmd
}

// start runs the driver for this process and returns once it answers. exited
// gets how it ended.
func (h *driverHome) start(extra ...string) (driver *os.Process, exited <-chan error) {
	h.t.Helper()
	cmd := h.command(append([]string{"--parent-pid", fmt.Sprint(os.Getpid())}, extra...)...)
	if err := cmd.Start(); err != nil {
		h.t.Fatal(err)
	}
	ended := make(chan error, 1)
	over := make(chan struct{})
	go func() { ended <- cmd.Wait(); close(over) }()
	h.t.Cleanup(func() { _ = cmd.Process.Kill(); <-over })
	h.waitReady()
	return cmd.Process, ended
}

// stop ends the driver the way the daemon does; it must exit cleanly.
func (h *driverHome) stop(driver *os.Process, exited <-chan error) {
	h.t.Helper()
	if err := driver.Signal(syscall.SIGTERM); err != nil {
		h.t.Fatal(err)
	}
	select {
	case err := <-exited:
		if err != nil {
			h.t.Fatalf("exit: %v\n%s", err, h.output())
		}
	case <-time.After(10 * time.Second):
		h.t.Fatalf("the driver did not exit:\n%s", h.output())
	}
}

func (h *driverHome) waitReady() {
	h.t.Helper()
	waitUntil(h.t, "the driver's socket", func() bool {
		conn, err := net.Dial("unix", h.socket())
		if err == nil {
			conn.Close()
		}
		return err == nil
	})
}

func (h *driverHome) request(method, path string, body any) (int, string) {
	h.t.Helper()
	var payload io.Reader
	if body != nil {
		raw, _ := json.Marshal(body)
		payload = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, "http://runtime"+path, payload)
	if err != nil {
		h.t.Fatal(err)
	}
	resp, err := h.client.Do(req)
	if err != nil {
		h.t.Fatalf("%s %s: %v\n%s", method, path, err, h.output())
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, string(raw)
}

// chat runs a turn; done carries its whole stream.
func (h *driverHome) chat(body map[string]any) (done <-chan string) {
	stream := make(chan string, 1)
	raw, _ := json.Marshal(body)
	go func() {
		resp, err := h.client.Post("http://runtime/v1/chat/completions", "application/json", bytes.NewReader(raw))
		if err != nil {
			stream <- err.Error()
			return
		}
		defer resp.Body.Close()
		text, _ := io.ReadAll(resp.Body)
		stream <- string(text)
	}()
	return stream
}

func (h *driverHome) finished(done <-chan string) string {
	h.t.Helper()
	select {
	case text := <-done:
		return text
	case <-time.After(15 * time.Second):
		h.t.Fatalf("the turn did not end:\n%s", h.output())
		return ""
	}
}

// knownPerson makes a turn eligible for a kept process.
func knownPerson(body map[string]any) map[string]any {
	body["env_vars"] = map[string]string{"COREMAN_PLATFORM": "feishu", "COREMAN_PLATFORM_USER_ID": "ann"}
	return body
}

// countingTurns reports a thread total of 100 tokens after the first turn and
// of 160 once resumed, and leaves a turn asked to WAIT open to steering.
func countingTurns() string {
	return appServerStub("total=160; "+resumeAs("fresh-thread"), `case "$line" in
*WAIT*) `+turnBegun+` ;;
*) say "{\"method\":\"thread/tokenUsage/updated\",\"params\":{\"threadId\":\"fresh-thread\",\"tokenUsage\":{\"total\":{\"inputTokens\":${total:-100},\"outputTokens\":1}}}}"
`+answerOn("fresh-thread", "ok")+` ;;
esac`)
}

// The driver takes the daemon's arguments, serves everything the daemon asks
// for on its private socket, and finds its sessions again after a restart.
func TestDriverServesTheDaemonOnItsSocket(t *testing.T) {
	h := newDriverHome(t, `[ "$1" = --version ] && { echo codex-cli 0.180.0; exit 0; }
`+countingTurns())
	driver, exited := h.start()
	if code, body := h.request("GET", "/health", nil); code != http.StatusOK || !strings.Contains(body, `"backend":"codex"`) {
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
	code, body := h.request("GET", "/v1/models", nil)
	var models struct {
		Object string
		Data   []struct{ ID string }
	}
	if err := json.Unmarshal([]byte(body), &models); err != nil || code != http.StatusOK || models.Object != "list" || len(models.Data) == 0 {
		t.Fatalf("/v1/models: %d %s", code, body)
	}
	listed := map[string]bool{}
	for _, m := range models.Data {
		listed[m.ID] = strings.HasPrefix(m.ID, "codex/")
	}
	if len(listed) != len(models.Data) || !listed[defaultModel] {
		t.Errorf("/v1/models: %s", body)
	}
	for id, prefixed := range listed {
		if !prefixed {
			t.Errorf("the platform sends %q to another backend", id)
		}
	}
	// An unknown path is a 404 too, but not this one.
	if code, body := h.request("POST", "/steer", map[string]string{"session_id": "s1", "steer_id": "1", "text": "x"}); code != http.StatusNotFound || !strings.Contains(body, "no_active_turn") {
		t.Errorf("/steer: %d %s", code, body)
	}

	first := h.finished(h.chat(message("s1", "hi")))
	if !strings.Contains(first, `"content":"ok"`) || !strings.Contains(first, `"prompt_tokens":100,`) {
		t.Fatalf("%s\n%s", first, h.output())
	}
	if code, body := h.request("GET", "/v1/stats", nil); code != http.StatusOK || !strings.Contains(body, "codex/m") {
		t.Errorf("/v1/stats: %d %s", code, body)
	}
	if code, body := h.request("GET", "/sessions", nil); code != http.StatusOK || !strings.Contains(body, `"session_id":"s1"`) {
		t.Errorf("/sessions: %d %s", code, body)
	}
	if code, body := h.request("GET", "/session/s1", nil); code != http.StatusOK || !strings.Contains(body, "<html") {
		t.Errorf("/session/s1: %d %.200s", code, body)
	}
	h.stop(driver, exited)

	h.start()
	second := h.finished(h.chat(message("s1", "again")))
	if p := h.params("thread/resume"); len(p) != 1 || p[0]["threadId"] != "fresh-thread" {
		t.Errorf("the conversation was not picked up again: %v", p)
	}
	// 160 is the thread's total, of which 100 were the first turn.
	if !strings.Contains(second, `"prompt_tokens":60,`) {
		t.Errorf("usage of the second turn:\n%s", second)
	}
	// "-" logs to the output the daemon rotates, not to a file.
	if left, _ := os.ReadDir(filepath.Join(h.dir, "cwd")); len(left) != 0 || !strings.Contains(h.output(), "POST /v1/chat/completions") {
		t.Errorf("working directory: %v, output:\n%s", left, h.output())
	}
}

// Without a daemon nobody can reach the driver any more, so it ends its turns
// and itself.
func TestDriverLeavesWithItsDaemon(t *testing.T) {
	h := newDriverHome(t, countingTurns())
	alive, held, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer alive.Close()
	driver := h.command()
	daemon := exec.Command("/bin/sh", append([]string{"-c", `"$0" "$@" --parent-pid $$ & wait`}, driver.Args...)...)
	daemon.Dir, daemon.Env, daemon.Stdout, daemon.Stderr = driver.Dir, driver.Env, driver.Stdout, driver.Stderr
	daemon.ExtraFiles = []*os.File{held} // open for as long as the driver or its codex lives
	daemon.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := daemon.Start(); err != nil {
		t.Fatal(err)
	}
	held.Close()
	defer syscall.Kill(-daemon.Process.Pid, syscall.SIGKILL) //nolint:errcheck
	h.waitReady()
	h.chat(message("s1", "WAIT"))
	waitUntil(t, "the turn", func() bool { return len(h.params("turn/start")) == 1 })

	_ = daemon.Process.Kill()
	_ = daemon.Wait()
	gone := make(chan struct{})
	go func() { _, _ = io.ReadAll(alive); close(gone) }()
	select {
	case <-gone:
	case <-time.After(10 * time.Second):
		t.Fatalf("the driver stayed:\n%s", h.output())
	}
	if len(h.find("CLOSED")) != 1 {
		t.Errorf("codex was not closed:\n%s", strings.Join(h.entries(), "\n"))
	}
}

// After a seat change the old driver is told to give up its idle codex, which
// still holds the old seat's login, while the turn it runs goes on to its end.
func TestRetiredDriverClosesIdleCodexAndFinishesItsTurn(t *testing.T) {
	h := newDriverHome(t, countingTurns())
	driver, exited := h.start()
	h.finished(h.chat(knownPerson(message("s-idle", "hi"))))
	if len(h.find("OPEN")) != 1 || len(h.find("CLOSED")) != 0 {
		t.Fatalf("the idle process should be kept:\n%s\n%s", strings.Join(h.entries(), "\n"), h.output())
	}
	idle := strings.TrimPrefix(h.entries()[h.find("OPEN")[0]], "OPEN ")
	running := h.chat(knownPerson(message("s-busy", "WAIT")))
	waitUntil(t, "the second turn", func() bool { return len(h.params("turn/start")) == 2 })

	if err := driver.Signal(syscall.SIGUSR1); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, "the idle process to close", func() bool { return len(h.find("CLOSED "+idle)) == 1 })
	if len(h.find("CLOSED")) != 1 {
		t.Fatal("the running turn lost its process")
	}
	waitUntil(t, "the running turn to take a message", func() bool {
		code, _ := h.request("POST", "/steer", map[string]string{"session_id": "s-busy", "steer_id": "77", "text": "finish"})
		return code == http.StatusOK
	})
	if body := h.finished(running); !strings.Contains(body, "steered answer") || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("%s\n%s", body, h.output())
	}
	if len(h.find("CLOSED")) != 2 {
		t.Error("a retired driver must not keep the process of its last turn")
	}
	h.stop(driver, exited)
}

// codex_keep_idle=false in the node's configuration.
func TestDriverToldNotToKeepClosesCodexAfterTheTurn(t *testing.T) {
	h := newDriverHome(t, countingTurns())
	h.start("--keep-idle", "0")
	h.finished(h.chat(knownPerson(message("s1", "hi"))))
	if len(h.find("CLOSED")) != 1 {
		t.Fatalf("still there:\n%s", h.output())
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
// old turn down. Two processes on one thread would garble the conversation.
func TestTurnsOfOneSessionRunOneAfterTheOther(t *testing.T) {
	cli := newCodexCLI(t, appServerStub(resumeAs("fresh-thread"), `case "$line" in
*WAIT*) `+turnBegun+` ;;
*) `+answerOn("fresh-thread", "ok")+` ;;
esac`))
	first := beginTurn(t, message("s-queue", "WAIT"))
	runningApp(t, "s-queue")

	raw, _ := json.Marshal(message("s-queue", "next"))
	body := &arrival{Reader: bytes.NewReader(raw), read: make(chan struct{})}
	second := postTurn(t, body)
	<-body.read

	// Another conversation is not held up, and its whole turn is time enough for
	// the waiting one to start if nothing held it back.
	if other := beginTurn(t, message("s-other", "hi")).wait(); !strings.Contains(other, `"content":"ok"`) {
		t.Fatal(other)
	}
	if n := len(cli.find("OPEN")); n != 2 {
		t.Fatalf("%d codex processes, the waiting turn must not have one", n)
	}

	first.stop()
	first.wait()
	if answer := second.wait(); !strings.Contains(answer, `"content":"ok"`) {
		t.Fatal(answer)
	}
	opened, closed := cli.find("OPEN"), cli.find("CLOSED")
	if len(opened) != 3 || len(closed) != 3 || closed[1] > opened[2] {
		t.Fatalf("the second turn started before the first had ended:\n%s", strings.Join(cli.entries(), "\n"))
	}
	if p := cli.params("thread/resume"); len(p) != 1 {
		t.Fatalf("the next turn continues the stopped one's thread: %v", p)
	}
}
