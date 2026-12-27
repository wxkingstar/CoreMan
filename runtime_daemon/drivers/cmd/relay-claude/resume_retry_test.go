package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/proc"
)

// recordedPid 读假 claude 写下的进程号；没写过返回 0。
func recordedPid(path string) int {
	data, _ := os.ReadFile(path)
	pid, _ := strconv.Atoi(strings.TrimSpace(string(data)))
	return pid
}

// killRecordedPid 用例失败时收掉留下的假 claude（它自己是进程组的组长）。
func killRecordedPid(t *testing.T, path string) {
	t.Cleanup(func() {
		if pid := recordedPid(path); pid > 0 {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
		}
	})
}

func processGone(pid int) bool {
	return pid == 0 || errors.Is(syscall.Kill(pid, 0), syscall.ESRCH)
}

// 用户在 claude 还没起来时就停止：随后起来的进程要当场收掉，不能带着完整的指令跑下去。
func TestStopBeforeLaunchKillsTheNewProcess(t *testing.T) {
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "pid")
	killRecordedPid(t, pidFile)
	writeFakeClaude(t, `echo $$ > "$PIDFILE"
exec sleep 30`)
	for try := 1; ; try++ {
		os.Remove(pidFile)
		lines, ready, handle := startClaudeStream([]string{"--model", "m"}, "hi", "", map[string]string{"PIDFILE": pidFile})
		if cmd := handle.abort(); cmd != nil {
			// 进程抢先登记上了，这次测不到，收掉再来。
			proc.KillGroup(cmd)
			waitReadyErr(t, ready)
			collectAllLines(t, lines)
			if try == 50 {
				t.Fatal("每次都是进程先登记，没赶上停止在前的情形")
			}
			continue
		}
		if err := waitReadyErr(t, ready); err == nil {
			t.Fatal("停止之后仍报告 claude 已就绪")
		}
		collectAllLines(t, lines)
		if pid := recordedPid(pidFile); !processGone(pid) {
			t.Fatalf("停止之后 claude 进程 %d 还在跑", pid)
		}
		return
	}
}

// 续聊的进程刚报完「会话不存在」用户就点了停止：重试的 claude 不能留下来继续干活。
// 假 claude 收到中断才报会话不存在，所以重试必然发生在停止之后。
func TestStopDuringResumeMissKillsTheRetry(t *testing.T) {
	root := withForkState(t)
	dir := installRecordingClaude(t, `case " $* " in
*" --resume "*)
  trap 'echo "No conversation found with session ID: sess-stop" >&2; exit 1' INT
  echo $$ > "$FAKE_DIR/first"
  while :; do sleep 0.05; done ;;
esac
echo $$ > "$FAKE_DIR/retry"
exec sleep 30
`)
	first, retry := filepath.Join(dir, "first"), filepath.Join(dir, "retry")
	handled := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(handled)
		chatCompletionsHandler(w, r)
	}))
	t.Cleanup(srv.Close)
	killRecordedPid(t, first)
	killRecordedPid(t, retry)

	body, _ := json.Marshal(map[string]any{
		"stream": true, "session_id": "sess-stop",
		"messages": []map[string]string{{"role": "user", "content": "hi"}},
	})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, srv.URL, bytes.NewReader(body))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	waitFor(t, "续聊的 claude 启动", func() bool { return recordedPid(first) > 0 })
	cancel()

	select {
	case <-handled:
	case <-time.After(5 * time.Second):
		t.Fatal("停止 5 秒后这一轮还占着会话")
	}
	// 重开会话时会先写一份从零开始的用量基线：有它才说明确实走到了重试。
	if _, err := os.Stat(filepath.Join(root, "sess-stop", "claude_usage.json")); err != nil {
		t.Fatalf("没有走到重试，用例没测到要测的情形: %v", err)
	}
	if pid := recordedPid(retry); !processGone(pid) {
		t.Fatalf("重试的 claude 进程 %d 在停止之后还在跑", pid)
	}
}

// 会话一会儿报「已存在」一会儿报「找不到」：起了四次还不行就报错，不能一直重启 claude。
func TestContradictorySessionErrorsStopRetrying(t *testing.T) {
	for name, fields := range requestShapes(map[string]any{"session_id": "topic", "fork_session_id": "group"}) {
		t.Run(name, func(t *testing.T) {
			withForkState(t)
			// 超过上限还在重启时让它成功，免得改坏后用例停不下来。
			dir := installRecordingClaude(t, `if [ "$(grep -c '^==$' "$FAKE_DIR/argv")" -le 6 ]; then
  case " $* " in
  *" --fork-session "*) echo 'Error: Session ID topic is already in use.' >&2 ;;
  *) echo 'No conversation found with session ID: topic' >&2 ;;
  esac
  exit 1
fi
`+replyOK)
			reply := postChatRequest(t, "hi", fields)
			if n := len(recordedLaunches(t, dir)); n != 4 {
				t.Errorf("claude 启动了 %d 次，应为 4 次", n)
			}
			if fields["stream"] == true {
				if !strings.Contains(reply, `"x_relay_error":true`) || !strings.Contains(reply, "data: [DONE]") {
					t.Errorf("没有以错误收尾: %s", reply)
				}
			} else if !strings.Contains(reply, `"server_error"`) {
				t.Errorf("没有返回错误: %s", reply)
			}
		})
	}
}

// 最长的一条正常退路（续自己 → 从群会话的分叉点分叉 → 从末尾分叉 → 重开）正好四次，上限不能更低。
func TestLongestFallbackStillAnswers(t *testing.T) {
	for name, fields := range requestShapes(map[string]any{
		"session_id": "topic", "fork_session_id": "group", "resume_fallback": "- 之前聊到周报",
	}) {
		t.Run(name, func(t *testing.T) {
			withForkState(t)
			resetMeter("topic") // 本机跑过这个会话，先续它自己
			turnPoints.store("group", "gone-point")
			dir := installRecordingClaude(t, `case " $* " in
*" --resume-session-at "*) echo 'No message found with message.uuid of: gone-point' >&2; exit 1 ;;
*" --resume "*) echo 'No conversation found with session ID' >&2; exit 1 ;;
esac
`+replyOK)
			if reply := postChatRequest(t, "hi", fields); !strings.Contains(reply, "ok") || strings.Contains(reply, "error") {
				t.Fatalf("回复 = %s", reply)
			}
			launches, stdin := recordedLaunches(t, dir), recordedLines(t, dir, "stdin")
			if len(launches) != 4 || hasArg(launches[3], "--resume") || flagValue(launches[3], "--session-id") != "topic" {
				t.Fatalf("启动过程 = %q", launches)
			}
			if !strings.Contains(stdin[3], "之前聊到周报") {
				t.Errorf("最后重开的会话没有带上续聊说明: %s", stdin[3])
			}
		})
	}
}

// claude 每轮都会先回显用户的消息，这不算有内容：之后一直不动仍要按启动超时杀掉。
func TestEchoedMessageDoesNotDisarmTheStartupTimeout(t *testing.T) {
	old := firstLineTimeout
	firstLineTimeout = time.Second // 假 claude 要来得及先回显
	t.Cleanup(func() { firstLineTimeout = old })
	pidFile := filepath.Join(t.TempDir(), "pid")
	killRecordedPid(t, pidFile)
	writeFakeClaude(t, `echo $$ > "$PIDFILE"
echo '{"type":"system","subtype":"init"}'
echo '{"type":"user","isReplay":true,"message":{"role":"user","content":"hi"}}'
exec sleep 30`)
	lines, ready, _ := startClaudeStream([]string{"--resume", "sess-echo"}, "hi", "", map[string]string{"PIDFILE": pidFile})
	if err := waitReadyErr(t, ready); err == nil {
		t.Fatal("回显之后没有任何回答，却报告 claude 已就绪")
	}
	collectAllLines(t, lines)
	if pid := recordedPid(pidFile); pid == 0 || !processGone(pid) {
		t.Fatalf("超时后 claude 进程 %d 还在", pid)
	}
}
