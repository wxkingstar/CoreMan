package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
)

// fakeRemote is a streamable HTTP MCP server with the given tools. It answers
// in SSE when sse is set, and records what it was called with.
type fakeRemote struct {
	tools []map[string]any
	sse   bool

	mu    sync.Mutex
	calls []map[string]any
	auth  []string
}

func (f *fakeRemote) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	var msg struct {
		ID     json.RawMessage `json:"id"`
		Method string          `json:"method"`
		Params map[string]any  `json:"params"`
	}
	_ = json.NewDecoder(r.Body).Decode(&msg)
	f.mu.Lock()
	f.auth = append(f.auth, r.Header.Get("Authorization"))
	f.mu.Unlock()
	if len(msg.ID) == 0 {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	var result any
	switch msg.Method {
	case "initialize":
		w.Header().Set("Mcp-Session-Id", "sess-1")
		result = map[string]any{"protocolVersion": "2025-06-18", "serverInfo": map[string]any{"name": "fake"},
			"capabilities": map[string]any{"tools": map[string]any{}, "extensions": map[string]any{"x": map[string]any{}}},
			"instructions": "Use whoami first."}
	case "tools/list":
		if r.Header.Get("Mcp-Session-Id") != "sess-1" {
			http.Error(w, "no session", http.StatusBadRequest)
			return
		}
		// Two pages, to exercise the cursor.
		half := len(f.tools) / 2
		if msg.Params["cursor"] == "p2" {
			result = map[string]any{"tools": f.tools[half:]}
		} else {
			result = map[string]any{"tools": f.tools[:half], "nextCursor": "p2"}
		}
	case "tools/call":
		f.mu.Lock()
		f.calls = append(f.calls, msg.Params)
		f.mu.Unlock()
		result = map[string]any{"content": []map[string]any{{"type": "text", "text": "called " + msg.Params["name"].(string)}}}
	default:
		data, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": msg.ID, "error": map[string]any{"code": -32601, "message": "Method not found"}})
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(data)
		return
	}
	data, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": msg.ID, "result": result})
	if f.sse {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, "event: message\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/progress\",\"params\":{}}\n\n")
		fmt.Fprintf(w, "event: message\ndata: %s\n\n", data)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write(data)
}

func toolsOfSize(n, schemaBytes int) []map[string]any {
	var tools []map[string]any
	for i := 0; i < n; i++ {
		tools = append(tools, map[string]any{
			"name":        fmt.Sprintf("tool_%02d", i),
			"description": fmt.Sprintf("Tool %d does a thing. More detail follows here.", i),
			"inputSchema": map[string]any{"type": "object", "properties": map[string]any{
				"q": map[string]any{"type": "string", "description": strings.Repeat("x", schemaBytes)}}},
		})
	}
	return tools
}

// session runs the gateway over the given client lines and returns the
// replies by id.
func gatewaySession(t *testing.T, url string, lines ...string) map[string]map[string]any {
	t.Helper()
	var out bytes.Buffer
	g := &mcpGateway{name: "system_looply_mcp", url: url, authorization: "Bearer tok", client: http.DefaultClient, w: &out}
	// Each line is answered before the next is sent, as agy does for the
	// handshake.
	replies := map[string]map[string]any{}
	for _, line := range lines {
		out.Reset()
		g.serve(context.Background(), strings.NewReader(line+"\n"))
		for _, raw := range strings.Split(strings.TrimSpace(out.String()), "\n") {
			if raw == "" {
				continue
			}
			var reply map[string]any
			if err := json.Unmarshal([]byte(raw), &reply); err != nil {
				t.Fatalf("reply %q: %v", raw, err)
			}
			replies[fmt.Sprint(reply["id"])] = reply
		}
	}
	return replies
}

const (
	initLine = `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{"roots":{}},"clientInfo":{"name":"agy"}}}`
	listLine = `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`
)

func toolNames(t *testing.T, reply map[string]any) []string {
	t.Helper()
	var names []string
	for _, tool := range reply["result"].(map[string]any)["tools"].([]any) {
		names = append(names, tool.(map[string]any)["name"].(string))
	}
	return names
}

func TestGatewayPassesSmallServersThrough(t *testing.T) {
	remote := &fakeRemote{tools: toolsOfSize(4, 100)}
	server := httptest.NewServer(remote)
	defer server.Close()
	replies := gatewaySession(t, server.URL, initLine, listLine,
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"tool_01","arguments":{"q":"a"}}}`)
	init := replies["1"]["result"].(map[string]any)
	if init["instructions"] != "Use whoami first." || fmt.Sprint(init["capabilities"]) != "map[tools:map[]]" {
		t.Fatalf("initialize=%v", init)
	}
	if got := strings.Join(toolNames(t, replies["2"]), ","); got != "tool_00,tool_01,tool_02,tool_03" {
		t.Fatalf("tools=%s", got)
	}
	if text := fmt.Sprint(replies["3"]["result"]); !strings.Contains(text, "called tool_01") {
		t.Fatalf("call=%s", text)
	}
	for _, auth := range remote.auth {
		if auth != "Bearer tok" {
			t.Fatalf("authorization=%q", auth)
		}
	}
}

func TestGatewayCompactsLargeServers(t *testing.T) {
	for _, sse := range []bool{false, true} {
		remote := &fakeRemote{tools: toolsOfSize(70, 1000), sse: sse}
		server := httptest.NewServer(remote)
		replies := gatewaySession(t, server.URL, initLine, listLine,
			`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"describe_tools","arguments":{"names":["tool_42","nope"]}}}`,
			`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"call_tool","arguments":{"name":"tool_69","arguments":{"q":"x"}}}}`,
			`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"call_tool","arguments":{"name":"missing"}}}`,
			`{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"describe_tools","arguments":{}}}`,
			`{"jsonrpc":"2.0","id":7,"method":"resources/list"}`)
		server.Close()

		if got := strings.Join(toolNames(t, replies["2"]), ","); got != "describe_tools,call_tool" {
			t.Fatalf("sse=%v tools=%s", sse, got)
		}
		listed, _ := json.Marshal(replies["2"]["result"])
		if len(listed) > 4096 || !strings.Contains(string(listed), "tool_00") || !strings.Contains(string(listed), "tool_69") {
			t.Fatalf("sse=%v compact list (%d bytes)=%s", sse, len(listed), listed)
		}
		described := fmt.Sprint(replies["3"]["result"])
		if !strings.Contains(described, `"name": "tool_42"`) || !strings.Contains(described, "xxxx") || !strings.Contains(described, "Unknown tools: nope") {
			t.Fatalf("sse=%v describe=%s", sse, described)
		}
		if text := fmt.Sprint(replies["4"]["result"]); !strings.Contains(text, "called tool_69") {
			t.Fatalf("sse=%v call=%s", sse, text)
		}
		if len(remote.calls) != 1 || remote.calls[0]["name"] != "tool_69" || fmt.Sprint(remote.calls[0]["arguments"]) != "map[q:x]" {
			t.Fatalf("sse=%v forwarded=%v", sse, remote.calls)
		}
		if result := replies["5"]["result"].(map[string]any); result["isError"] != true {
			t.Fatalf("sse=%v missing tool=%v", sse, result)
		}
		if summary := fmt.Sprint(replies["6"]["result"]); !strings.Contains(summary, "- tool_07: Tool 7 does a thing.\n") {
			t.Fatalf("sse=%v summary=%s", sse, summary)
		}
		if fmt.Sprint(replies["7"]["error"]) != "map[code:-32601 message:Method not found]" {
			t.Fatalf("sse=%v passthrough error=%v", sse, replies["7"])
		}
	}
}

func TestGatewayReportsUnreachableRemote(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "nope", http.StatusUnauthorized)
	}))
	defer server.Close()
	replies := gatewaySession(t, server.URL, initLine)
	if msg := fmt.Sprint(replies["1"]["error"]); !strings.Contains(msg, "HTTP 401") {
		t.Fatalf("error=%s", msg)
	}
}

// The servers agy saw on runtime-05 (2026-12-09): the gateway keeps the tool
// list well under agy's ~55 KB budget, where passing them through did not.
func TestGatewayFitsTheTurnUnderAgyBudget(t *testing.T) {
	servers := map[string][2]int{ // tools, average declaration bytes
		"coreman_collaboration": {3, 560}, "coreman_systems": {4, 1660}, "system_coreman_tasks": {21, 850},
		"system_looply_mcp": {70, 1200}, "coreman_feishu_personal": {112, 475}, "coreman_feishu_docs": {55, 540},
	}
	before, after := 0, 0
	for name, shape := range servers {
		tools := make([]gatewayTool, 0, shape[0])
		for _, raw := range toolsOfSize(shape[0], shape[1]-150) {
			data, _ := json.Marshal(raw)
			var tool gatewayTool
			_ = json.Unmarshal(data, &tool)
			tools = append(tools, tool)
		}
		for _, tool := range tools {
			before += declarationBytes(tool)
		}
		if !shouldCompact(tools) {
			for _, tool := range tools {
				after += declarationBytes(tool)
			}
			continue
		}
		data, _ := json.Marshal(compactTools(name, tools))
		after += len(data)
	}
	if before < 150<<10 || after > 30<<10 {
		t.Fatalf("before=%d after=%d", before, after)
	}
}
