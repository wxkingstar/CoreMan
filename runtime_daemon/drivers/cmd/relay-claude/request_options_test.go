package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/sessions"
)

// 这里的用例都从 JSON 请求走到真正启动的假 claude：字段漏接、参数丢了都不会报错，
// 只有看 claude 收到的参数、目录和输入才知道。

// recordLaunch 是假 claude 的开头：记下每次启动的参数、工作目录和第一条输入。
// 流式的一轮 stdin 一直开着，所以只读一行。
const recordLaunch = `case "$*" in --version) echo '2.1.358 (Claude Code)'; exit 0 ;; esac
{ printf '%s\n' "$@"; echo '=='; } >> "$FAKE_DIR/argv"
pwd -P >> "$FAKE_DIR/cwd"
IFS= read -r message
printf '%s\n' "$message" >> "$FAKE_DIR/stdin"
`

// replyOK 是一轮正常的回答。
const replyOK = `echo '{"type":"system","subtype":"init"}'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}'
echo '{"type":"result","subtype":"success","result":"ok"}'
`

// installRecordingClaude 装上会记录启动情况的假 claude，返回记录所在目录。
func installRecordingClaude(t *testing.T, script string) string {
	t.Helper()
	writeFakeClaude(t, recordLaunch+script)
	dir := t.TempDir()
	t.Setenv("FAKE_DIR", dir)
	old := sessionStore
	sessionStore = sessions.New(t.TempDir())
	t.Cleanup(func() { sessionStore = old })
	return dir
}

func recordedLines(t *testing.T, dir, name string) []string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		t.Fatalf("假 claude 没有启动过: %v", err)
	}
	return strings.Split(strings.TrimSuffix(string(data), "\n"), "\n")
}

// recordedLaunches 返回每次启动的完整参数。
func recordedLaunches(t *testing.T, dir string) [][]string {
	t.Helper()
	var all [][]string
	var one []string
	for _, line := range recordedLines(t, dir, "argv") {
		if line == "==" {
			all, one = append(all, one), nil
			continue
		}
		one = append(one, line)
	}
	return all
}

// flagValue 取某个参数的值；没有这个参数返回 "(无)"。
func flagValue(args []string, flag string) string {
	if i := slices.Index(args, flag); i >= 0 && i+1 < len(args) {
		return args[i+1]
	}
	return "(无)"
}

func postChatRequest(t *testing.T, text string, fields map[string]any) string {
	t.Helper()
	body := map[string]any{"messages": []map[string]string{{"role": "user", "content": text}}}
	for k, v := range fields {
		body[k] = v
	}
	data, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(data)))
	return rec.Body.String()
}

// requestShapes 是处理函数里三条不同的执行路径：流式、带客户端工具的流式、非流式。
func requestShapes(fields map[string]any) map[string]map[string]any {
	shapes := map[string]map[string]any{
		"流式":     {"stream": true},
		"带工具的流式": {"stream": true, "tools": []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup"}}}},
		"非流式":    {},
	}
	for _, shape := range shapes {
		for k, v := range fields {
			shape[k] = v
		}
	}
	return shapes
}

// 换运行时后节点上没有旧会话：平台给的续聊说明要跟着重开的那次启动进去，而且只管这一次请求。
func TestRequestResumeFallbackReachesTheFreshSession(t *testing.T) {
	for name, fields := range requestShapes(map[string]any{"session_id": "sess-moved"}) {
		t.Run(name, func(t *testing.T) {
			dir := installRecordingClaude(t, `case " $* " in
*" --resume sess-moved "*) echo 'No conversation found with session ID: sess-moved' >&2; exit 1 ;;
esac
`+replyOK)
			fields["resume_fallback"] = "- 之前聊到周报"
			if reply := postChatRequest(t, "继续", fields); !strings.Contains(reply, "ok") {
				t.Fatalf("回复 = %s", reply)
			}
			delete(fields, "resume_fallback")
			postChatRequest(t, "再来", fields)

			launches, stdin := recordedLaunches(t, dir), recordedLines(t, dir, "stdin")
			if len(launches) != 4 || len(stdin) != 4 {
				t.Fatalf("启动 %d 次，应为两轮各两次: %q", len(launches), launches)
			}
			if flagValue(launches[1], "--session-id") != "sess-moved" || !strings.Contains(stdin[1], "之前聊到周报") {
				t.Errorf("重开的会话没有带上续聊说明: 参数 %q 输入 %s", launches[1], stdin[1])
			}
			for _, i := range []int{0, 2, 3} {
				if strings.Contains(stdin[i], "之前聊到周报") {
					t.Errorf("第 %d 次启动不该带续聊说明: %s", i+1, stdin[i])
				}
			}
		})
	}
}

// 飞书话题继承群会话：第一轮直接从群会话分叉；没再要求分叉的下一轮只续自己的会话。
func TestRequestForkSourceStartsTheSessionFromIt(t *testing.T) {
	for name, fields := range requestShapes(map[string]any{"session_id": "topic"}) {
		t.Run(name, func(t *testing.T) {
			withForkState(t)
			dir := installRecordingClaude(t, `case " $* " in
*" --resume topic "*) echo 'No conversation found with session ID: topic' >&2; exit 1 ;;
esac
`+replyOK)
			fields["fork_session_id"] = "group"
			if reply := postChatRequest(t, "接着群里说", fields); !strings.Contains(reply, "ok") {
				t.Fatalf("回复 = %s", reply)
			}
			launches := recordedLaunches(t, dir)
			if len(launches) != 1 || !hasArg(launches[0], "--fork-session") ||
				flagValue(launches[0], "--resume") != "group" || flagValue(launches[0], "--session-id") != "topic" {
				t.Fatalf("第一轮应直接从群会话分叉: %q", launches)
			}

			delete(fields, "fork_session_id")
			postChatRequest(t, "再来", fields)
			for _, args := range recordedLaunches(t, dir)[1:] {
				if hasArg(args, "--fork-session") {
					t.Errorf("没有要求分叉的一轮又分叉了一次: %q", args)
				}
			}
		})
	}
}

// 没做完就断掉的一轮不能当成分叉点，哪怕下一轮没有任何回答就报了结果。
func TestForkNeverStartsAtAnUnfinishedTurn(t *testing.T) {
	withForkState(t)
	dir := installRecordingClaude(t, `case "$message" in
*半截*) echo '{"type":"assistant","uuid":"half-done","message":{"content":[{"type":"text","text":"做到一半"}]}}'; exit 0 ;;
*报错*) echo '{"type":"result","subtype":"error_during_execution","is_error":true,"result":"overloaded"}'; exit 0 ;;
esac
`+replyOK)
	for _, text := range []string{"半截", "报错"} {
		postChatRequest(t, text, map[string]any{"session_id": "group"})
	}
	postChatRequest(t, "话题", map[string]any{"session_id": "topic", "fork_session_id": "group"})

	launches := recordedLaunches(t, dir)
	last := launches[len(launches)-1]
	if !hasArg(last, "--fork-session") || hasArg(last, "--resume-session-at") {
		t.Fatalf("分叉停在了没做完的一轮上: %q", last)
	}
}

// claude 在员工自己的工作目录里跑；续聊失败重开的那次也一样。
func TestClaudeRunsInTheRequestedWorkingDir(t *testing.T) {
	for name, fields := range requestShapes(map[string]any{"session_id": "sess-dir"}) {
		t.Run(name, func(t *testing.T) {
			dir := installRecordingClaude(t, `case " $* " in
*" --resume "*) echo 'No conversation found with session ID: sess-dir' >&2; exit 1 ;;
esac
`+replyOK)
			workspace, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			fields["working_dir"] = workspace
			postChatRequest(t, "hi", fields)
			if got := recordedLines(t, dir, "cwd"); !reflect.DeepEqual(got, []string{workspace, workspace}) {
				t.Fatalf("claude 的目录 = %q，应都是 %s", got, workspace)
			}
		})
	}
}

// 少一个基础参数，claude 照样能跑：模型会变成 CLI 默认的，正文会等整段写完才出来。
func TestBaseClaudeArguments(t *testing.T) {
	args, _ := buildClaudeArgs(&openai.ChatCompletionRequest{}, "claude-haiku-5-5", textPrompt("hi"), "")
	want := []string{
		"--model", "claude-haiku-5-5",
		"--verbose",
		"--output-format", "stream-json",
		"--include-partial-messages",
		"--input-format", "stream-json",
		"--permission-prompt-tool", "stdio",
		"--permission-mode", "bypassPermissions",
		"--max-turns", "20",
	}
	if got := withoutMCP(args); !reflect.DeepEqual(got, want) {
		t.Fatalf("基础参数\n得到 %q\n应为 %q", got, want)
	}
}

// 员工的设置逐项传给 claude；没设的不带，由 CLI 用自己的默认值。
func TestRequestSettingsReachClaude(t *testing.T) {
	const none = "(无)"
	for _, tc := range []struct {
		name   string
		fields map[string]any
		want   map[string]string
	}{
		{"什么都没设", nil, map[string]string{
			"--model": defaultModel, "--max-turns": "20", "--effort": none,
			"--permission-mode": "bypassPermissions", "--allowedTools": none, "--add-dir": none, "--settings": none,
		}},
		{"设了模型、步数和思考强度", map[string]any{"model": "claude-haiku-5-5", "max_turns": 200, "effort": "high"},
			map[string]string{"--model": "claude-haiku-5-5", "--max-turns": "200", "--effort": "high"}},
		{"带厂商前缀的模型名", map[string]any{"model": "anthropic/claude-sonnet-5-6"},
			map[string]string{"--model": "claude-sonnet-5-6"}},
		{"别家的模型名换成对应的", map[string]any{"model": "gpt-4o"}, map[string]string{"--model": "sonnet"}},
		{"节点体检", map[string]any{"max_turns": 1, "permission_mode": "plan", "session_id": ""},
			map[string]string{"--model": defaultModel, "--max-turns": "1", "--permission-mode": "plan", "--resume": none}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := installRecordingClaude(t, replyOK)
			postChatRequest(t, "hi", tc.fields)
			args := recordedLaunches(t, dir)[0]
			for flag, want := range tc.want {
				if got := flagValue(args, flag); got != want {
					t.Errorf("%s = %q，应为 %q", flag, got, want)
				}
			}
		})
	}
	if defaultModel == "" {
		t.Error("默认模型是空的")
	}
}
