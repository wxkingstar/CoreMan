package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// shownTurn is what one stream showed the user.
type shownTurn struct {
	text, finish string
	thinking     []string
	tools        []openai.ToolCall
}

func readStream(t *testing.T, body string) shownTurn {
	t.Helper()
	var s shownTurn
	for _, line := range strings.Split(body, "\n") {
		if !strings.HasPrefix(line, "data: {") {
			continue
		}
		var chunk openai.ChatCompletionResponse
		if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &chunk); err != nil {
			t.Fatal(err)
		}
		for _, choice := range chunk.Choices {
			if choice.FinishReason != nil {
				s.finish = *choice.FinishReason
			}
			if choice.Delta == nil {
				continue
			}
			s.text += choice.Delta.ContentString()
			s.tools = append(s.tools, choice.Delta.ToolCalls...)
			if choice.Delta.Thinking != "" {
				s.thinking = append(s.thinking, choice.Delta.Thinking)
			}
		}
	}
	return s
}

// The platform never sends a permission mode for a conversation. With less than
// full access commands would have no network and could not write shared folders.
func TestTurnsHaveFullAccessByDefault(t *testing.T) {
	cli := newCodexCLI(t, appServerStub(resumeAs("fresh-thread"), answerOn("fresh-thread", "ok")))
	for _, text := range []string{"first", "second"} {
		if s := readStream(t, beginTurn(t, message("s-access", text)).wait()); s.finish != "stop" {
			t.Fatalf("%+v", s)
		}
	}
	for _, method := range []string{"thread/start", "thread/resume"} {
		if p := cli.params(method); len(p) != 1 || p[0]["sandbox"] != "danger-full-access" || p[0]["approvalPolicy"] != "never" {
			t.Errorf("%s: %v", method, p)
		}
	}
}

func TestPermissionModesReachCodex(t *testing.T) {
	cli := newCodexCLI(t, appServerStub("", answerOn("fresh-thread", "ok")))
	for i, tc := range []struct{ mode, sandbox string }{
		{"bypassPermissions", "danger-full-access"}, {"full-auto", "workspace-write"}, {"readonly", "read-only"}, {"read-only", "read-only"},
	} {
		req := message("s-mode-"+tc.mode, "hi")
		req["permission_mode"] = tc.mode
		beginTurn(t, req).wait()
		if p := cli.params("thread/start"); len(p) != i+1 || p[i]["sandbox"] != tc.sandbox {
			t.Errorf("%s: %v", tc.mode, p)
		}
	}
}

// A conversation often opens with a table or a PDF. Codex takes only images as
// attachments, so the message itself must say where the file is.
func TestFirstMessageNamesItsFile(t *testing.T) {
	cli := newCodexCLI(t, appServerStub("", answerOn("fresh-thread", "ok")))
	work := t.TempDir()
	file := map[string]any{"type": "file_url", "file_url": map[string]string{"url": "data:text/csv;base64,YSxiCjEsMgo=", "filename": "table.csv"}}
	for i, tc := range []struct {
		session, before string
		content         []any
	}{
		{"s-file", "User: sum it up\n[File: ", []any{map[string]string{"type": "text", "text": "sum it up"}, file}},
		{"s-only-file", "User: [File: ", []any{file}},
	} {
		req := message(tc.session, tc.content)
		req["working_dir"] = work
		beginTurn(t, req).wait()
		started := cli.params("turn/start")
		if len(started) != i+1 {
			t.Fatalf("%d turns", len(started))
		}
		input := started[i]["input"].([]any)
		text := input[0].(map[string]any)["text"].(string)
		path, named := strings.CutPrefix(text, tc.before)
		path = strings.TrimSuffix(path, "]")
		if !named || len(input) != 1 || filepath.Dir(path) != filepath.Join(work, ".relay_uploads", tc.session) {
			t.Fatalf("codex was told %v", input)
		}
		if data, err := os.ReadFile(path); err != nil || string(data) != "a,b\n1,2\n" {
			t.Fatalf("%q %v", data, err)
		}
	}
}

func TestReasoningAndWebSearchAreShown(t *testing.T) {
	newCodexCLI(t, appServerStub("", turnBegun+`
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"reasoning","id":"r","summary":["Look at the listing.","Then compare prices."]}}}'
say '{"method":"item/started","params":{"threadId":"fresh-thread","item":{"type":"webSearch","id":"w","query":"camera prices"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"webSearch","id":"w","query":"camera prices"}}}'
say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}'`))
	s := readStream(t, beginTurn(t, message("s-think", "hi")).wait())
	if len(s.thinking) == 0 || s.thinking[0] != "Look at the listing.\n\nThen compare prices." {
		t.Errorf("thinking = %q", s.thinking)
	}
	if len(s.tools) != 1 || s.tools[0].Function.Name != "web_search" || s.tools[0].Function.Arguments != `{"query":"camera prices"}` {
		t.Errorf("tools = %+v", s.tools)
	}
}

// A tool that writes a whole file carries it in its arguments. The stream must
// stay small enough for the reverse channel and the conversation record.
func TestLargeToolItemsAreCutInTheStream(t *testing.T) {
	big := strings.Repeat("x", 100_000)
	newCodexCLI(t, appServerStub("", turnBegun+`
say '{"method":"item/started","params":{"threadId":"fresh-thread","item":{"type":"mcpToolCall","id":"t","server":"files","tool":"write","arguments":{"content":"`+big+`"},"status":"inProgress"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"mcpToolCall","id":"t","server":"files","tool":"write","arguments":{"content":"`+big+`"},"status":"completed"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"commandExecution","id":"c","command":"cat big.txt","status":"completed","exitCode":0,"aggregatedOutput":"`+big+`"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"agentMessage","id":"a","text":"written"}}}'
say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}'`))
	s := readStream(t, beginTurn(t, message("s-large", "hi")).wait())
	if s.text != "written" || s.finish != "stop" || len(s.tools) != 2 {
		t.Fatalf("text=%q finish=%q tools=%d", s.text, s.finish, len(s.tools))
	}
	arguments := s.tools[0].Function.Arguments
	if s.tools[0].Function.Name != "mcp__files__write" || len(arguments) > 1000 || !json.Valid([]byte(arguments)) || !strings.Contains(arguments, `"truncated":true`) {
		t.Errorf("%d bytes of arguments: %.200s", len(arguments), arguments)
	}
	cut := 0
	for _, text := range s.thinking {
		if len(text) > maxToolDetailBytes+200 {
			t.Errorf("one step carries %d bytes: %.80s", len(text), text)
		}
		if strings.Contains(text, "已截断") {
			cut++
		}
	}
	if cut != 3 { // the call, its result and the command's output
		t.Errorf("%d steps say that they were cut", cut)
	}
}

// Group documents are mounted for a Feishu group, and for a work task wherever
// it runs. Any other turn gets neither the server nor its credential.
func TestFeishuDocsMountInTheThread(t *testing.T) {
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
			cli := newCodexCLI(t, appServerStub("", answerOn("fresh-thread", "ok")))
			req := message("s-docs", "hi")
			req["env_vars"] = map[string]string{
				"COREMAN_PLATFORM": tc.platform, "COREMAN_CHAT_TYPE": tc.chat, "COREMAN_FEISHU_DOCS_SCOPE": tc.scope,
				"COREMAN_FEISHU_DOCS_URL": "https://docs.example.com/mcp", "COREMAN_FEISHU_DOCS_TOKEN": "docs-token",
			}
			beginTurn(t, req).wait()
			started := cli.params("thread/start")
			if len(started) != 1 {
				t.Fatalf("%d threads", len(started))
			}
			config := started[0]["config"].(map[string]any)
			server, _ := json.Marshal(config["mcp_servers.coreman_feishu_docs"])
			want := `{"enabled":false,"url":"` + disabledMCPURL + `"}`
			if tc.mounted {
				want = `{"enabled":true,"http_headers":{"Authorization":"Bearer docs-token"},"url":"https://docs.example.com/mcp"}`
			}
			if string(server) != want {
				t.Errorf("coreman_feishu_docs = %s", server)
			}
			if seen := len(cli.find("docs-token")) > 0; seen != tc.mounted {
				t.Errorf("credential handed over: %v", seen)
			}
		})
	}
}
