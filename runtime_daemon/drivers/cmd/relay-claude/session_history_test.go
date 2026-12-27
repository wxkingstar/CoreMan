package main

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
	"clawrelay-api/pkg/sessions"
)

// sessionHistory 用新的存储读一个会话落盘的记录，和驱动重启后会话查看页看到的一样。
// 每条写成「类型 内容」。
func sessionHistory(t *testing.T, sessionID string) []string {
	t.Helper()
	var out []string
	for _, ev := range sessions.New(sessionStore.AbsDir()).GetOrCreate(sessionID).Events() {
		var data struct {
			Messages []openai.ChatMessage `json:"messages"`
			Text     string               `json:"text"`
			Tool     string               `json:"tool"`
			ID       string               `json:"id"`
			Input    string               `json:"input"`
			Usage    *openai.UsageInfo    `json:"usage"`
			Error    string               `json:"error"`
		}
		if err := json.Unmarshal(ev.Data, &data); err != nil {
			t.Fatal(err)
		}
		switch ev.Type {
		case "request":
			out = append(out, "request "+data.Messages[len(data.Messages)-1].ContentString())
		case "tool_use":
			out = append(out, fmt.Sprintf("tool_use %s %s %s", data.Tool, data.ID, data.Input))
		case "response_done":
			tokens := 0
			if data.Usage != nil {
				tokens = data.Usage.TotalTokens
			}
			out = append(out, fmt.Sprintf("response_done %d", tokens))
		default:
			out = append(out, ev.Type+" "+strings.TrimSpace(data.Text+data.Error))
		}
	}
	return out
}

// fullTurn 是有思考、有工具、有正文的一轮，格式与 claude 的 stream-json 一致。
const fullTurn = `cat <<'EVENTS'
{"type":"system","subtype":"init"}
{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"先看目录"}}}
{"type":"stream_event","event":{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tool-1","name":"Bash"}}}
{"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"command\":\"ls\"}"}}}
{"type":"stream_event","event":{"type":"content_block_stop","index":1}}
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tool-1","content":"report.txt"}]}}
{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"有一份报告"}}}
{"type":"result","subtype":"success","result":"有一份报告","usage":{"input_tokens":30,"output_tokens":4}}
EVENTS
`

// 会话查看页靠这份记录还原一轮：问了什么、怎么想的、用了什么工具、答了什么。
// 缺一项聊天照常，查问题时才发现没有依据。
func TestTurnIsWrittenToTheSessionHistory(t *testing.T) {
	want := map[string][]string{
		"流式": {
			"request 目录里有什么",
			"thinking_delta 先看目录",
			`tool_use Bash tool-1 {"command":"ls"}`,
			"thinking_delta 工具参数 · Bash\n" + `{"command":"ls"}`,
			"thinking_delta 工具结果 · tool-1\nreport.txt",
			"response_delta 有一份报告",
			"response_done 34",
		},
		"带工具的流式": {
			"request 目录里有什么",
			`tool_use Bash tool-1 {"command":"ls"}`,
			"response_delta 有一份报告",
			"response_done 34",
		},
		"非流式": {
			"request 目录里有什么",
			"response_delta 有一份报告",
			"response_done 34",
		},
	}
	for name, fields := range requestShapes(map[string]any{"session_id": "sess-history"}) {
		t.Run(name, func(t *testing.T) {
			installRecordingClaude(t, fullTurn)
			postChatRequest(t, "目录里有什么", fields)
			if got := sessionHistory(t, "sess-history"); !reflect.DeepEqual(got, want[name]) {
				t.Fatalf("会话记录\n得到 %q\n应为 %q", got, want[name])
			}
		})
	}
}

// 后台阶段里接入的一轮、以及后台任务做完后自己续出来的一轮，也要留在同一份记录里。
func TestBackgroundPhaseTurnsAreWrittenToTheSessionHistory(t *testing.T) {
	e := newLiveEnv(t)
	deadline := deadlineIn(time.Hour)
	e.startLiveSession("sess-bg-history", deadline)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-bg-history", "u1", "第二个问题", deadline, nil))
	chat.rest(5 * time.Second)
	want := []string{
		"request spawn work",
		"response_delta reply:Human: spawn work",
		"response_done 11",
		"request 第二个问题",
		"response_delta reply:Human: 第二个问题",
		"response_done 40", // claude 报的是整个进程的累计 80，减去第一轮的 40
	}
	if got := sessionHistory(t, "sess-bg-history"); !reflect.DeepEqual(got, want) {
		t.Fatalf("会话记录\n得到 %q\n应为 %q", got, want)
	}

	e.touch("complete_t1")
	want = append(want, "response_delta reply:done t1 BG-OK", "response_done 40")
	waitFor(t, "后台任务做完后续出来的一轮写进会话记录", func() bool {
		return reflect.DeepEqual(sessionHistory(t, "sess-bg-history"), want)
	})
}

// 后台阶段里接入的一轮做到一半 claude 没了：已经答出来的部分和结束都要记下，查看页不能停在半截。
func TestJoinedTurnCutShortIsClosedInTheSessionHistory(t *testing.T) {
	e := newLiveEnv(t)
	deadline := deadlineIn(time.Hour)
	e.startLiveSession("sess-cut", deadline)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-cut", "u1", "hang", deadline, nil))
	chat.until("reply:Human: hang", 5*time.Second)
	proc.KillGroup(lookupLive("sess-cut").p.cmd)
	chat.rest(5 * time.Second)
	want := []string{"request hang", "response_delta reply:Human: hang", "error ", "response_done 0"}
	got := sessionHistory(t, "sess-cut")
	if len(got) == 7 && len(got[5]) > len("error ") {
		want[2] = got[5] // 原因的措辞不在这里核对，有就行
	}
	if len(got) != 7 || got[5] == "error " || !reflect.DeepEqual(got[3:], want) {
		t.Fatalf("会话记录\n得到 %q\n最后四条应为 %q", got, want)
	}
}
