package main

import (
	"bufio"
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
	"reflect"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// 建路由、读启动参数、监听 socket、打开用量基线和分叉点都只写在 main 里，其他用例是自己拼的。
// 这里让测试二进制以子进程方式再跑一次自己，执行真正的 main。
const runMainEnv = "RELAY_CLAUDE_TEST_RUN_MAIN"

// TestDriverMain 是那个子进程的入口，平常运行时什么都不做。
func TestDriverMain(t *testing.T) {
	if os.Getenv(runMainEnv) != "1" {
		return
	}
	args := os.Args[slices.Index(os.Args, "--")+1:]
	os.Args = append([]string{"relay-claude"}, args...)
	flag.CommandLine = flag.NewFlagSet(os.Args[0], flag.ExitOnError)
	main()
}

type driverProcess struct {
	t      *testing.T
	cmd    *exec.Cmd
	dir    string // 工作目录
	output string // 标准输出和错误输出的文件
	exited chan struct{}
	client *http.Client
}

// startDriver 按给定参数启动驱动；不等它就绪。
func startDriver(t *testing.T, env []string, args ...string) *driverProcess {
	t.Helper()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	d := &driverProcess{t: t, dir: dir, output: filepath.Join(dir, "driver.out"), exited: make(chan struct{})}
	out, err := os.Create(d.output)
	if err != nil {
		t.Fatal(err)
	}
	defer out.Close()
	d.cmd = exec.Command(self, append([]string{"-test.run=^TestDriverMain$", "--"}, args...)...)
	d.cmd.Dir = dir
	d.cmd.Env = append(append(os.Environ(), runMainEnv+"=1"), env...)
	d.cmd.Stdout, d.cmd.Stderr = out, out
	if err := d.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	go func() { _ = d.cmd.Wait(); close(d.exited) }()
	t.Cleanup(d.stop)
	return d
}

func (d *driverProcess) stop() {
	_ = d.cmd.Process.Signal(syscall.SIGTERM)
	select {
	case <-d.exited:
	case <-time.After(20 * time.Second):
		_ = d.cmd.Process.Kill()
		<-d.exited
	}
}

func (d *driverProcess) log() string {
	data, _ := os.ReadFile(d.output)
	return string(data)
}

// waitExit 等驱动自己退出，返回退出码。
func (d *driverProcess) waitExit(why string) int {
	d.t.Helper()
	select {
	case <-d.exited:
		return d.cmd.ProcessState.ExitCode()
	case <-time.After(10 * time.Second):
		d.t.Fatalf("%s，驱动却没有退出:\n%s", why, d.log())
		return 0
	}
}

// serveDriver 用守护进程启动驱动时的那几个参数起一个驱动（见 runtime_daemon/daemon.py 的
// _start_driver），等到型号列表能取到为止——守护进程也是这样判断它起来了。
func serveDriver(t *testing.T, sessionsDir string, env []string, extra ...string) (d *driverProcess, socket string) {
	t.Helper()
	// 用例名很长时 t.TempDir() 会超过 unix socket 路径的长度上限。
	socketDir, err := os.MkdirTemp("", "drv")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(socketDir) })
	socket = filepath.Join(socketDir, "s")
	args := []string{"--parent-pid", strconv.Itoa(os.Getpid()), "--socket", socket, "--sessions-dir", sessionsDir}
	if !slices.Contains(extra, "--log-file") {
		args = append(args, "--log-file", "-")
	}
	d = startDriver(t, env, append(args, extra...)...)
	d.client = &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", socket)
		},
	}}
	t.Cleanup(d.client.CloseIdleConnections)
	deadline := time.Now().Add(10 * time.Second)
	for {
		resp, err := d.client.Get("http://driver/v1/models")
		if err == nil {
			resp.Body.Close()
			return d, socket
		}
		select {
		case <-d.exited:
			t.Fatalf("驱动没起来就退出了:\n%s", d.log())
		case <-time.After(20 * time.Millisecond):
		}
		if time.Now().After(deadline) {
			t.Fatalf("驱动 10 秒还没就绪: %v\n%s", err, d.log())
		}
	}
}

func (d *driverProcess) request(method, path, body string) (status int, reply string) {
	d.t.Helper()
	req, _ := http.NewRequest(method, "http://driver"+path, strings.NewReader(body))
	resp, err := d.client.Do(req)
	if err != nil {
		d.t.Fatalf("%s %s: %v\n%s", method, path, err, d.log())
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		d.t.Fatalf("%s %s: %v", method, path, err)
	}
	return resp.StatusCode, string(data)
}

// ask 发一轮非流式对话，返回这一轮上报的输入、输出用量。
func (d *driverProcess) ask(fields string) string {
	d.t.Helper()
	status, reply := d.request(http.MethodPost, "/v1/chat/completions", `{"messages":[{"role":"user","content":"hi"}]`+fields+`}`)
	var body openai.ChatCompletionResponse
	if err := json.Unmarshal([]byte(reply), &body); err != nil || status != http.StatusOK || body.Usage == nil {
		d.t.Fatalf("回复 %d %s\n%s", status, reply, d.log())
	}
	return fmt.Sprintf("%d/%d", body.Usage.PromptTokens, body.Usage.CompletionTokens)
}

// 守护进程启动驱动用的参数和之后要访问的每条路径：漏注册一条，插话、后台任务、会话查看就整项 404。
func TestDriverServesEveryPathOverItsSocket(t *testing.T) {
	installRecordingClaude(t, replyOK)
	sessionsDir := filepath.Join(t.TempDir(), "claude")
	d, socket := serveDriver(t, sessionsDir, nil)

	if info, err := os.Stat(socket); err != nil {
		t.Error(err)
	} else if info.Mode().Perm() != 0o600 {
		t.Errorf("socket 权限 = %v，应只有本用户能访问", info.Mode())
	}
	const unknown = `{"session_id":"nobody","steer_id":"s1","task_id":"t1","reason":"user","text":"hi"}`
	for _, tc := range []struct {
		method, path, body string
		status             int
		want               string
	}{
		{"POST", "/v1/chat/completions", `{"session_id":"sess-1","messages":[{"role":"user","content":"hi"}]}`, 200, `"content":"ok"`},
		{"GET", "/v1/models", "", 200, `"id":"` + defaultModel + `"`},
		{"GET", "/v1/stats", "", 200, `"rate_limits":null`},
		{"GET", "/health", "", 200, `"status":"healthy"`},
		{"GET", "/sessions", "", 200, `"session_id":"sess-1"`},
		{"GET", "/session/sess-1", "", 200, "response_delta"},
		{"GET", "/live/list", "", 200, `{"sessions":[]}`},
		// 会话不存在时各自的回答；路径没注册时是「404 page not found」。
		{"POST", "/live/attach", unknown, 404, `"not_live"`},
		{"POST", "/live/stop_task", unknown, 404, `"not_live"`},
		{"POST", "/live/close", unknown, 404, `"not_live"`},
		{"POST", "/steer", unknown, 404, `"no_active_turn"`},
	} {
		if status, reply := d.request(tc.method, tc.path, tc.body); status != tc.status || !strings.Contains(reply, tc.want) {
			t.Errorf("%s %s = %d %.300s，应为 %d 且含 %s", tc.method, tc.path, status, reply, tc.status, tc.want)
		}
	}
	// 会话查看页经守护进程读这条事件流，读完历史后一直开着。
	resp, err := d.client.Get("http://driver/session/sess-1/events")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	history := ""
	for lines := bufio.NewScanner(resp.Body); !strings.Contains(history, "history_end") && lines.Scan(); {
		history += lines.Text() + "\n"
	}
	if !strings.Contains(history, `"type":"response_delta"`) || !strings.Contains(history, "history_end") {
		t.Errorf("会话事件流 = %s", history)
	}

	if _, err := os.Stat(filepath.Join(sessionsDir, "sess-1.jsonl")); err != nil {
		t.Errorf("会话记录没有写进指定目录: %v", err)
	}
	if !strings.Contains(d.log(), "HTTP POST /v1/chat/completions") {
		t.Errorf("日志应写到标准输出，由守护进程收:\n%s", d.log())
	}
	if files, _ := os.ReadDir(d.dir); len(files) != 1 {
		t.Errorf("驱动在当前目录多写了文件: %v", files)
	}
}

// 几条后台任务的路径在会话不存在时回答都一样，接错了处理函数看不出来：用一个真有后台任务的会话
// 分清它们。
func TestDriverRoutesBackgroundSessionRequests(t *testing.T) {
	bin, fakeDir := t.TempDir(), t.TempDir()
	if err := os.WriteFile(filepath.Join(bin, "claude"), []byte(fakeLiveClaude), 0o755); err != nil {
		t.Fatal(err)
	}
	d, _ := serveDriver(t, t.TempDir(), []string{
		"FAKE_DIR=" + fakeDir, "PATH=" + bin + string(os.PathListSeparator) + os.Getenv("PATH"),
	})
	expect := func(method, path, body string, status int, want string) {
		t.Helper()
		if got, reply := d.request(method, path, body); got != status || !strings.Contains(reply, want) {
			t.Fatalf("%s %s = %d %.300s，应为 %d 且含 %s", method, path, got, reply, status, want)
		}
	}
	expect("POST", "/v1/chat/completions", string(chatBody("sess-bg", "u1", "spawn work", deadlineIn(time.Hour), nil)), 200, "data: [DONE]")
	expect("GET", "/live/list", "", 200, `"session_id":"sess-bg"`)
	expect("POST", "/live/stop_task", `{"session_id":"sess-bg"}`, 400, "task_id is required")
	expect("POST", "/live/close", `{"session_id":"sess-bg"}`, 400, "reason must be")

	// 接上后台事件流，关掉会话后它要收到结束再断开。
	resp, err := d.client.Post("http://driver/live/attach", "application/json", strings.NewReader(`{"session_id":"sess-bg"}`))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	expect("POST", "/live/close", `{"session_id":"sess-bg","reason":"user"}`, 200, `"ok":true`)
	events, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != 200 || !strings.Contains(string(events), "background_end") || !strings.Contains(string(events), "[DONE]") {
		t.Fatalf("后台事件流 = %d %v %s", resp.StatusCode, err, events)
	}
	expect("GET", "/live/list", "", 200, `{"sessions":[]}`)
}

// 守护进程没了（被强杀、升级换掉）驱动要自己退出，不能留下来占着会话和 claude 进程。
func TestDriverExitsWithoutItsDaemon(t *testing.T) {
	socketDir, err := os.MkdirTemp("", "drv")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(socketDir) })
	d := startDriver(t, nil, "--parent-pid", strconv.Itoa(os.Getpid()+1), "--socket", filepath.Join(socketDir, "s"),
		"--sessions-dir", t.TempDir(), "--log-file", "-")
	if code := d.waitExit("父进程不是守护进程"); code != 0 {
		t.Fatalf("退出码 %d:\n%s", code, d.log())
	}
}

// cumulativeTurns 是一个续聊时报累计用量的假 claude：第 N 轮报 N×100 输入、N×10 输出，
// 裸用量固定 7/7；第一次续聊找不到会话。
const cumulativeTurns = `case " $* " in
*" --resume sess-1 "*) [ -s "$FAKE_DIR/ran" ] || { echo 'No conversation found with session ID: sess-1' >&2; exit 1; } ;;
esac
echo x >> "$FAKE_DIR/ran"
n=$(grep -c x "$FAKE_DIR/ran")
echo '{"type":"assistant","uuid":"point-'$n'","message":{"content":[{"type":"text","text":"ok"}]}}'
echo '{"type":"result","subtype":"success","result":"ok","usage":{"input_tokens":7,"output_tokens":7},"modelUsage":{"m":{"inputTokens":'$n'00,"outputTokens":'$n'0}}}'
`

// 续聊的每一轮只上报自己的用量，新话题从群会话最后做完的一轮分叉。两样都靠会话目录里的
// 记录，换一个驱动进程（升级、换席位）也要接得上。
func TestDriverKeepsUsageBaselineAndForkPointAcrossRestarts(t *testing.T) {
	dir := installRecordingClaude(t, cumulativeTurns)
	sessionsDir := t.TempDir()

	d, _ := serveDriver(t, sessionsDir, nil)
	if got := d.ask(`,"session_id":"sess-1"`); got != "100/10" {
		t.Errorf("第一轮用量 = %s，应为 100/10", got)
	}
	d.stop()

	d, _ = serveDriver(t, sessionsDir, nil)
	if got := d.ask(`,"session_id":"sess-1"`); got != "100/10" {
		t.Errorf("第二轮用量 = %s，应为 100/10（累计 200/20 减去第一轮）", got)
	}
	d.stop()

	d, _ = serveDriver(t, sessionsDir, nil)
	if got := d.ask(`,"session_id":"topic","fork_session_id":"sess-1"`); got != "100/10" {
		t.Errorf("新话题第一轮用量 = %s，应为 100/10，不含群会话之前的", got)
	}
	launches := recordedLaunches(t, dir)
	fork := launches[len(launches)-1]
	if flagValue(fork, "--resume") != "sess-1" || flagValue(fork, "--resume-session-at") != "point-2" ||
		flagValue(fork, "--session-id") != "topic" || !hasArg(fork, "--fork-session") {
		t.Errorf("新话题应从群会话第二轮结束处分叉: %q", fork)
	}
}

// 其余启动参数：默认模型、代理、日志文件，以及启动超时的环境变量。
func TestDriverStartupSettingsTakeEffect(t *testing.T) {
	dir := installRecordingClaude(t, `echo "$HTTP_PROXY $HTTPS_PROXY $http_proxy $https_proxy" >> "$FAKE_DIR/proxy"
case "$message" in *卡住*) exec sleep 30 ;; esac
`+replyOK)
	logFile := filepath.Join(t.TempDir(), "driver.log")
	d, _ := serveDriver(t, t.TempDir(), []string{"RELAY_FIRST_LINE_TIMEOUT_SECS=1"},
		"--model", "claude-haiku-5-5", "--proxy", "http://192.0.2.1:7890", "--log-file", logFile)
	if status, reply := d.request("POST", "/v1/chat/completions", `{"messages":[{"role":"user","content":"hi"}]}`); status != 200 {
		t.Fatalf("回复 %d %s", status, reply)
	}
	if got := flagValue(recordedLaunches(t, dir)[0], "--model"); got != "claude-haiku-5-5" {
		t.Errorf("请求没给模型时用了 %q，应为启动参数指定的", got)
	}
	proxy := "http://192.0.2.1:7890"
	if got := recordedLines(t, dir, "proxy")[0]; got != strings.Join([]string{proxy, proxy, proxy, proxy}, " ") {
		t.Errorf("claude 拿到的代理 = %q", got)
	}
	if data, _ := os.ReadFile(logFile); !strings.Contains(string(data), "HTTP POST /v1/chat/completions") {
		t.Errorf("日志文件里没有这次请求: %s", data)
	}
	// 一声不吭的 claude 按设定的 1 秒杀掉；默认是 90 秒，那时这里的请求早已超时。
	if status, reply := d.request("POST", "/v1/chat/completions", `{"messages":[{"role":"user","content":"卡住"}]}`); status != 500 {
		t.Errorf("卡住的一轮 = %d %s", status, reply)
	}
}

// 不经守护进程单独运行时监听本机端口，只对本机开放；端口被占要报错退出。
func TestDriverListensOnTheGivenLocalPort(t *testing.T) {
	taken, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer taken.Close()
	port := strconv.Itoa(taken.Addr().(*net.TCPAddr).Port)
	d := startDriver(t, nil, "--port", port, "--sessions-dir", t.TempDir(), "--log-file", "-")
	if code := d.waitExit("端口已被占用"); code == 0 || !strings.Contains(d.log(), "listen tcp 127.0.0.1:"+port) {
		t.Fatalf("退出码 %d:\n%s", code, d.log())
	}
}

func TestDriverPrintsItsVersion(t *testing.T) {
	d := startDriver(t, nil, "--version")
	if code := d.waitExit("只问版本"); code != 0 || strings.TrimSpace(d.log()) != version {
		t.Fatalf("退出码 %d，输出 %q，应为 %q", code, d.log(), version)
	}
}

// 平台按这份清单决定给不给节点发对应的功能，少一项就整项关掉。守护进程那边认同一份清单
// （tests/unit/test_claude_driver_capabilities.py）。
func TestHealthDeclaresEveryCapability(t *testing.T) {
	installRecordingClaude(t, "")
	data, err := os.ReadFile(filepath.Join("testdata", "health_capabilities.json"))
	if err != nil {
		t.Fatal(err)
	}
	var names []string
	if err := json.Unmarshal(data, &names); err != nil {
		t.Fatal(err)
	}
	want := map[string]bool{}
	for _, name := range names {
		want[name] = true
	}

	rec := httptest.NewRecorder()
	healthHandler(rec, httptest.NewRequest(http.MethodGet, "/health", nil))
	var health struct {
		Status       string          `json:"status"`
		LiveSessions bool            `json:"live_sessions"`
		Capabilities map[string]bool `json:"capabilities"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &health); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(health.Capabilities, want) {
		t.Errorf("声明的能力\n得到 %v\n应为 %v", health.Capabilities, want)
	}
	if health.Status != "healthy" || !health.LiveSessions {
		t.Errorf("健康状态 = %s", rec.Body.String())
	}
}

// 守护进程靠型号列表判断驱动起来没有，再把第一个当成节点的模型名；默认模型也得在里面。
func TestModelListIncludesTheDefaultModel(t *testing.T) {
	rec := httptest.NewRecorder()
	modelsHandler(rec, httptest.NewRequest(http.MethodGet, "/v1/models", nil))
	var list struct {
		Object string `json:"object"`
		Data   []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &list); err != nil || rec.Code != http.StatusOK {
		t.Fatalf("%d %s %v", rec.Code, rec.Body.String(), err)
	}
	var ids []string
	for _, m := range list.Data {
		ids = append(ids, m.ID)
	}
	if list.Object != "list" || len(ids) == 0 || slices.Contains(ids, "") || !slices.Contains(ids, defaultModel) {
		t.Fatalf("型号列表 = %s，默认模型 %q", rec.Body.String(), defaultModel)
	}
}

// 空闲节点只靠体检这一轮（非流式、不带会话）刷新订阅额度。
func TestHealthCheckTurnRefreshesTheQuota(t *testing.T) {
	saved := rateLimits
	t.Cleanup(func() { rateLimits = saved })
	rateLimits = &rateLimitStore{}
	installRecordingClaude(t, `echo '{"type":"rate_limit_event","rate_limit_info":{"unifiedWindows":{"five_hour":{"utilization":0.42,"resetsAt":1792394400},"seven_day":{"utilization":0.9,"resetsAt":1792468800}}}}'
`+replyOK)
	postChatRequest(t, "Reply OK. Do not use any tools.", map[string]any{"session_id": "", "max_turns": 1, "permission_mode": "plan"})

	rec := httptest.NewRecorder()
	statsHandler(rec, httptest.NewRequest(http.MethodGet, "/v1/stats", nil))
	var stats struct {
		RateLimits *rateLimitSnapshot `json:"rate_limits"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &stats); err != nil {
		t.Fatal(err)
	}
	got := stats.RateLimits
	if got == nil || got.FiveHour == nil || got.SevenDay == nil {
		t.Fatalf("额度没有刷新: %s", rec.Body.String())
	}
	if got.FiveHour.UsedPercentage != 42 || got.FiveHour.ResetsAt != 1792394400 ||
		got.SevenDay.UsedPercentage != 90 || got.SevenDay.ResetsAt != 1792468800 {
		t.Fatalf("额度 = %+v %+v", *got.FiveHour, *got.SevenDay)
	}
}
