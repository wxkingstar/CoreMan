package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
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

	"clawrelay-api/pkg/proc"
)

func processGone(pid int) bool { return syscall.Kill(pid, 0) == syscall.ESRCH }

// readPIDs waits for a fake codex to write n process ids, one per line.
func readPIDs(t *testing.T, path string, n int) []int {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		data, _ := os.ReadFile(path)
		if strings.Count(string(data), "\n") < n {
			continue
		}
		pids := make([]int, n)
		for i, field := range strings.Fields(string(data))[:n] {
			fmt.Sscan(field, &pids[i])
		}
		return pids
	}
	t.Fatal("codex was not started")
	return nil
}

// A user who stops right after sending must not have the work done anyway.
func TestLeavingBeforeAnyOutputEndsTheProcess(t *testing.T) {
	withSessionState(t)
	record := filepath.Join(t.TempDir(), "pids")
	t.Setenv("RECORD", record)
	// Like app-server, it takes its commands along once its stdin is closed.
	fakeCodex(t, `/bin/sleep 300 </dev/null >/dev/null 2>&1 &
printf '%s\n%s\n' $$ $! > "$RECORD"
while IFS= read -r line; do :; done
kill $!
`)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	left := make(chan struct{})
	go func() {
		defer close(left)
		body := `{"stream":true,"session_id":"s-left","messages":[{"role":"user","content":"hi"}]}`
		chatCompletionsHandler(httptest.NewRecorder(), httptest.NewRequest("POST", "/", strings.NewReader(body)).WithContext(ctx))
	}()
	pids := readPIDs(t, record, 2)
	t.Cleanup(func() {
		if !processGone(pids[0]) {
			_ = syscall.Kill(-pids[0], syscall.SIGKILL)
			<-left
		}
	})
	cancel()
	select {
	case <-left:
	case <-time.After(10 * time.Second):
		t.Fatal("the turn goes on after the user left")
	}
	for _, pid := range pids {
		for i := 0; i < 300 && !processGone(pid); i++ {
			time.Sleep(10 * time.Millisecond)
		}
		if !processGone(pid) {
			t.Errorf("process %d is still running", pid)
		}
	}
	release, free := proc.TryAcquireSession("s-left")
	if !free {
		t.Fatal("the session is still taken")
	}
	release()
}

// The MCP servers reach codex in thread/start and thread/resume; nothing on the
// command line stands in for them there.
func TestThreadRequestsCarryThePlatformServers(t *testing.T) {
	withSessionState(t)
	applog := filepath.Join(t.TempDir(), "app.log")
	t.Setenv("APPLOG", applog)
	fakeCodex(t, appServerStub(resumeAs("fresh-thread"), answerOn("fresh-thread", "ok")))
	send := func(session string, env map[string]string) {
		t.Helper()
		raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": session, "env_vars": env, "messages": []map[string]string{{"role": "user", "content": "hi"}}})
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", bytes.NewReader(raw)))
		if !strings.Contains(rec.Body.String(), `"content":"ok"`) {
			t.Fatal(rec.Body.String())
		}
	}
	feishu := map[string]string{
		"COREMAN_PLATFORM": "feishu", "COREMAN_CHAT_TYPE": "single",
		"COREMAN_COLLABORATION_URL": "https://mcp.example.com/c", "COREMAN_COLLABORATION_TOKEN": "t-collab",
		"COREMAN_FEISHU_PERSONAL_URL": "https://mcp.example.com/f", "COREMAN_FEISHU_PERSONAL_TOKEN": "t-feishu",
		"COREMAN_SYSTEMS_MCP_URL": "https://mcp.example.com/s", "COREMAN_SYSTEMS_MCP_TOKEN": "t-systems",
		"COREMAN_SYSTEM_MCPS": `[{"key":"crm","url":"https://crm.example.com/mcp"},{"key":"hr","url":""}]`, "BOT_TOKEN_CRM": "t-crm",
	}
	send("s-feishu", feishu) // thread/start
	send("s-feishu", feishu) // thread/resume
	send("s-wecom", map[string]string{
		"COREMAN_PLATFORM": "wecom", "COREMAN_CHAT_TYPE": "single",
		"COREMAN_WECOM_PERSONAL_URL": "https://mcp.example.com/w", "COREMAN_WECOM_PERSONAL_TOKEN": "t-wecom",
	})

	on := func(url, token string) string {
		return `{"enabled":true,"http_headers":{"Authorization":"Bearer ` + token + `"},"url":"` + url + `"}`
	}
	const off = `{"enabled":false,"url":"http://127.0.0.1:1/disabled"}`
	speaker := map[string]string{
		"coreman_collaboration": on("https://mcp.example.com/c", "t-collab"), "coreman_feishu_personal": on("https://mcp.example.com/f", "t-feishu"),
		"coreman_wecom_personal": off, "system_crm": on("https://crm.example.com/mcp", "t-crm"), "system_hr": off,
		// A read passed on to a business system may take a minute there; codex gives up after one by default.
		"coreman_systems": `{"enabled":true,"http_headers":{"Authorization":"Bearer t-systems"},"tool_timeout_sec":90,"url":"https://mcp.example.com/s"}`,
	}
	want := []struct {
		method  string
		servers map[string]string
	}{
		{"thread/start", speaker}, {"thread/resume", speaker},
		{"thread/start", map[string]string{"coreman_wecom_personal": on("https://mcp.example.com/w", "t-wecom"), "coreman_feishu_personal": off, "coreman_collaboration": off, "coreman_systems": off}},
	}
	data, _ := os.ReadFile(applog)
	seen := 0
	for _, line := range strings.Split(string(data), "\n") {
		var request struct {
			Method string `json:"method"`
			Params struct {
				Config map[string]json.RawMessage `json:"config"`
			} `json:"params"`
		}
		if json.Unmarshal([]byte(line), &request) != nil || request.Params.Config == nil {
			continue
		}
		if seen == len(want) || request.Method != want[seen].method {
			t.Fatalf("unexpected request %d: %s", seen, line)
		}
		for name, server := range want[seen].servers {
			if got := string(request.Params.Config["mcp_servers."+name]); got != server {
				t.Errorf("%s %d, %s:\n got %s\nwant %s", request.Method, seen, name, got, server)
			}
		}
		seen++
	}
	if seen != len(want) {
		t.Fatalf("%d of %d requests", seen, len(want))
	}
}

const timedDriverArgs = "RELAY_CODEX_TIMED_DRIVER"

// TestTimedDriverProcess is the driver of the tests below: main itself, in a
// process of its own, because its timers never stop once they are running.
func TestTimedDriverProcess(t *testing.T) {
	args := os.Getenv(timedDriverArgs)
	if args == "" {
		return
	}
	// The memory of this machine must not decide what is kept.
	availableMemory = func() (int64, bool) { return 64 << 30, true }
	groupMemory = func() map[int]int64 {
		groups := map[int]int64{}
		for _, w := range kept() {
			groups[w.proc.cmd.Process.Pid] = 1 << 20
		}
		return groups
	}
	os.Args = append([]string{"relay-codex"}, strings.Split(args, "\n")...)
	main()
}

// startTimedDriver runs the driver with a fake codex, which finds its own
// directory in $DIR, and returns that directory and a client for the driver.
func startTimedDriver(t *testing.T, script string, flags ...string) (string, *http.Client) {
	t.Helper()
	dir, err := os.MkdirTemp("", "cm-codex-") // a socket path has to be short
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	if err := os.WriteFile(filepath.Join(dir, "codex"), []byte("#!/bin/sh\n"+script), 0700); err != nil {
		t.Fatal(err)
	}
	socket := filepath.Join(dir, "driver.sock")
	args := append([]string{"-socket", socket, "-parent-pid", fmt.Sprint(os.Getpid()), "-sessions-dir", filepath.Join(dir, "sessions"), "-log-file", "-"}, flags...)
	cmd := exec.Command(os.Args[0], "-test.run=^TestTimedDriverProcess$")
	cmd.Env = append(os.Environ(), timedDriverArgs+"="+strings.Join(args, "\n"), "DIR="+dir, "PATH="+dir+":/bin:/usr/bin", "CODEX_HOME="+filepath.Join(dir, "home"))
	var out bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &out
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Signal(syscall.SIGTERM)
		kill := time.AfterFunc(20*time.Second, func() { _ = cmd.Process.Kill() })
		defer kill.Stop()
		_ = cmd.Wait()
		if t.Failed() {
			t.Log(out.String())
		}
	})
	for i := 0; i < 1000; i++ {
		if conn, err := net.Dial("unix", socket); err == nil {
			conn.Close()
			return dir, &http.Client{Transport: &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "unix", socket)
			}}}
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("the driver did not start")
	return "", nil
}

// streamedLines posts a streamed request and hands every line to each; it ends
// with the stream or after limit.
func streamedLines(client *http.Client, limit time.Duration, body string, each func(line string)) string {
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", "http://driver/v1/chat/completions", strings.NewReader(body))
	resp, err := client.Do(req)
	if err != nil {
		return err.Error()
	}
	defer resp.Body.Close()
	var out strings.Builder
	for s := bufio.NewScanner(resp.Body); s.Scan(); {
		out.WriteString(s.Text() + "\n")
		if each != nil {
			each(s.Text())
		}
	}
	return out.String()
}

// The platform and the node agent drop a stream after 120 silent seconds, so a
// long build only survives on keepalives. This waits for a real one, about 30
// seconds; the codex process stays silent until it was seen.
func TestSilentCodexKeepsTheStreamOpen(t *testing.T) {
	t.Parallel()
	dir, client := startTimedDriver(t, `say() { printf '%s\n' "$1"; }
silence() { while [ ! -e "$DIR/$1" ]; do sleep 0.05; done; }
while IFS= read -r line; do
  id=${line#*'"id":'}; id=${id%%,*}
  case "$line" in
    *'"method":"initialize"'*) say "{\"id\":$id,\"result\":{}}" ;;
    *'"method":"thread/start"'*)
      case "$line" in *silent-first*) silence first ;; esac
      say "{\"id\":$id,\"result\":{\"thread\":{\"id\":\"t\"}}}" ;;
    *'"method":"turn/start"'*)
      `+turnBegun+`
      say '{"method":"item/completed","params":{"threadId":"t","item":{"type":"agentMessage","id":"a","text":"building"}}}'
      case "$line" in *silent-later*) silence later ;; esac
      say '{"method":"item/completed","params":{"threadId":"t","item":{"type":"agentMessage","id":"b","text":"built"}}}'
      say '{"method":"turn/completed","params":{"threadId":"t","turn":{"id":"u1","status":"completed"}}}' ;;
  esac
done
`)
	streams := map[string]chan string{"first": make(chan string, 1), "later": make(chan string, 1)}
	for phase, stream := range streams {
		go func() {
			body := `{"stream":true,"session_id":"` + phase + `","messages":[{"role":"system","content":"silent-` + phase + `"},{"role":"user","content":"silent-` + phase + `"}]}`
			stream <- streamedLines(client, 45*time.Second, body, func(line string) {
				if line == ": keepalive" {
					_ = os.WriteFile(filepath.Join(dir, phase), nil, 0600)
				}
			})
		}()
	}
	for phase, stream := range streams {
		body := <-stream
		alive, begun, ended := strings.Index(body, ": keepalive"), strings.Index(body, `"content":"building"`), strings.Index(body, `"content":"built"`)
		if alive < 0 || ended < alive || (phase == "first") != (alive < begun) || !strings.Contains(body, `"finish_reason":"stop"`) {
			t.Errorf("silent %s:\n%s", phase, body)
		}
	}
}

// Nobody writes to the node any more: the process kept for a session still has
// to go once it was idle long enough. This waits for the real sweep, which comes
// every 30 seconds.
func TestIdleKeptProcessIsClosedWithoutAnotherTurn(t *testing.T) {
	t.Parallel()
	dir, client := startTimedDriver(t, `printf '%s\n' $$ >> "$DIR/pids"
mkdir -p "$CODEX_HOME/sessions/2026/01/02"
echo '{}' > "$CODEX_HOME/sessions/2026/01/02/rollout-x-fresh-thread.jsonl"
`+appServerStub(resumeAs("fresh-thread"), answerOn("fresh-thread", "ok")), "-keep-idle", "10s")
	answer := streamedLines(client, 20*time.Second, `{"stream":true,"session_id":"s","env_vars":{"COREMAN_PLATFORM_USER_ID":"ann"},"messages":[{"role":"user","content":"hi"}]}`, nil)
	if !strings.Contains(answer, `"content":"ok"`) {
		t.Fatal(answer)
	}
	pid := readPIDs(t, filepath.Join(dir, "pids"), 1)[0]
	if processGone(pid) {
		t.Fatal("the process was not kept")
	}
	for deadline := time.Now().Add(45 * time.Second); !processGone(pid); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the idle process is still running")
		}
	}
}

// The driver as it is started: it meters each turn against the one before, and
// with -keep-idle 0 no process outlives its turn.
func TestDriverMetersTurnsAndKeepsNothingWhenToldSo(t *testing.T) {
	t.Parallel()
	dir, client := startTimedDriver(t, `printf '%s\n' $$ >> "$DIR/pids"
mkdir -p "$CODEX_HOME/sessions/2026/01/02"
echo '{}' > "$CODEX_HOME/sessions/2026/01/02/rollout-x-fresh-thread.jsonl"
`+appServerStub(resumeAs("fresh-thread"), `TOTAL=$(cat "$DIR/total")
`+reportTotals+answerInThread), "-keep-idle", "0")
	for turn, c := range []struct{ total, reported string }{
		{`{"inputTokens":100,"outputTokens":10}`, `"prompt_tokens":100,"completion_tokens":10,`},
		{`{"inputTokens":250,"outputTokens":25}`, `"prompt_tokens":150,"completion_tokens":15,`},
	} {
		if err := os.WriteFile(filepath.Join(dir, "total"), []byte(c.total), 0600); err != nil {
			t.Fatal(err)
		}
		answer := streamedLines(client, 20*time.Second, `{"stream":true,"stream_options":{"include_usage":true},"session_id":"s","env_vars":{"COREMAN_PLATFORM_USER_ID":"ann"},"messages":[{"role":"user","content":"hi"}]}`, nil)
		if !strings.Contains(answer, `"content":"done"`) || !strings.Contains(answer, c.reported) {
			t.Fatalf("turn %d, want %s:\n%s", turn+1, c.reported, answer)
		}
		pid := readPIDs(t, filepath.Join(dir, "pids"), turn+1)[turn]
		for deadline := time.Now().Add(10 * time.Second); !processGone(pid); time.Sleep(10 * time.Millisecond) {
			if time.Now().After(deadline) {
				t.Fatalf("the process of turn %d is still running", turn+1)
			}
		}
	}
}
