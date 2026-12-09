package main

// MCP gateway: `relay-antigravity mcp-gateway --name N --url U` is a stdio MCP
// server that relays one remote (streamable HTTP) MCP server for agy.
//
// Why: agy 1.5.19 loads every tool of a server passed in ACP `mcpServers`
// eagerly (its lazy loading and `call_mcp_tool` are off for these sessions)
// and keeps only as many tool declarations as fit a budget of roughly 55-60 KB
// of schema, smallest first. The rest are dropped without a word. A turn that
// mounts the Feishu personal tools (112 tools, ~53 KB) next to the Looply MCP
// (70 tools, ~84 KB) therefore lost every tool over ~850 bytes: systems_call,
// systems_search, mysql_query, catalog_search, browser_open...
//
// A server whose tools fit gatewayInlineBytes is relayed unchanged. A larger
// one is presented as two tools, describe_tools and call_tool, so all of its
// tools stay reachable at a fixed, small cost; this is the lazy loading agy
// does not do here. The bearer token arrives in the environment, never on the
// command line.

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	gatewayCommand  = "mcp-gateway"
	gatewayTokenEnv = "COREMAN_MCP_GATEWAY_AUTHORIZATION"
	// gatewayInlineBytes is the most a server's tool list may weigh and still
	// be passed through. Six servers at this size stay under agy's budget.
	gatewayInlineBytes = 8 << 10
	gatewayTimeout     = 120 * time.Second
	describeToolName   = "describe_tools"
	callToolName       = "call_tool"
)

// gatewayServer mounts a remote server through the gateway. Without the
// driver's own path it falls back to mounting the server directly.
func gatewayServer(name, url, token string) mcpServer {
	self, err := os.Executable()
	if err != nil {
		return remote(name, url, token)
	}
	return mcpServer{
		Name:    name,
		Command: self,
		Args:    []string{gatewayCommand, "--name", name, "--url", url},
		Env:     []nameValue{{gatewayTokenEnv, "Bearer " + token}},
	}
}

type rpcFrame struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id,omitempty"`
	Method  string          `json:"method,omitempty"`
	Params  json.RawMessage `json:"params,omitempty"`
	Result  json.RawMessage `json:"result,omitempty"`
	Error   json.RawMessage `json:"error,omitempty"`
}

type gatewayTool struct {
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	InputSchema json.RawMessage `json:"inputSchema"`
	raw         json.RawMessage
}

// mcpGateway relays one client (agy, over stdio) to one remote server.
type mcpGateway struct {
	name, url, authorization string
	client                   *http.Client

	mu       sync.Mutex
	session  string // Mcp-Session-Id from the remote
	protocol string // negotiated protocol version
	tools    []gatewayTool
	compact  bool

	out sync.Mutex
	w   io.Writer
}

func runGateway(args []string) int {
	fs := flag.NewFlagSet(gatewayCommand, flag.ContinueOnError)
	name := fs.String("name", "", "server name the agent sees")
	url := fs.String("url", "", "remote MCP endpoint (streamable HTTP)")
	if err := fs.Parse(args); err != nil || *name == "" || *url == "" {
		fmt.Fprintln(os.Stderr, "usage: relay-antigravity mcp-gateway --name NAME --url URL")
		return 2
	}
	g := &mcpGateway{
		name: *name, url: *url, authorization: os.Getenv(gatewayTokenEnv),
		client: &http.Client{Timeout: gatewayTimeout}, w: os.Stdout,
	}
	g.serve(context.Background(), os.Stdin)
	return 0
}

func (g *mcpGateway) serve(ctx context.Context, r io.Reader) {
	reader := bufio.NewReaderSize(r, 1<<20)
	var wg sync.WaitGroup
	for {
		line, err := reader.ReadBytes('\n')
		if line = bytes.TrimSpace(line); len(line) > 0 {
			var frame rpcFrame
			if json.Unmarshal(line, &frame) != nil {
				g.write(rpcFrame{JSONRPC: "2.0", ID: json.RawMessage("null"), Error: errorJSON(-32700, "Parse error")})
			} else if frame.Method == "initialize" {
				// Nothing may overtake the handshake: it sets the remote session.
				if reply := g.handle(ctx, frame); reply != nil {
					g.write(*reply)
				}
			} else if frame.Method != "" {
				wg.Add(1)
				go func() {
					defer wg.Done()
					if reply := g.handle(ctx, frame); reply != nil {
						g.write(*reply)
					}
				}()
			}
		}
		if err != nil {
			break
		}
	}
	wg.Wait()
}

func (g *mcpGateway) write(frame rpcFrame) {
	frame.JSONRPC = "2.0"
	data, _ := json.Marshal(frame)
	g.out.Lock()
	defer g.out.Unlock()
	_, _ = g.w.Write(append(data, '\n'))
}

func errorJSON(code int, message string) json.RawMessage {
	data, _ := json.Marshal(rpcError{code, message})
	return data
}

func resultJSON(v any) json.RawMessage {
	data, _ := json.Marshal(v)
	return data
}

// handle answers one client message; notifications get no reply.
func (g *mcpGateway) handle(ctx context.Context, frame rpcFrame) *rpcFrame {
	notification := len(frame.ID) == 0
	reply := func(result json.RawMessage, err error) *rpcFrame {
		if notification {
			return nil
		}
		if err != nil {
			var remoteErr *remoteRPCError
			if errors.As(err, &remoteErr) {
				return &rpcFrame{ID: frame.ID, Error: remoteErr.raw}
			}
			return &rpcFrame{ID: frame.ID, Error: errorJSON(-32603, err.Error())}
		}
		return &rpcFrame{ID: frame.ID, Result: result}
	}
	switch frame.Method {
	case "initialize":
		return reply(g.initialize(ctx, frame.Params))
	case "ping":
		return reply(resultJSON(map[string]any{}), nil)
	case "tools/list":
		return reply(g.listTools(ctx))
	case "tools/call":
		return reply(g.callTool(ctx, frame.Params))
	}
	if notification {
		_, _ = g.post(ctx, frame.Method, frame.Params, true)
		return nil
	}
	return reply(g.post(ctx, frame.Method, frame.Params, false))
}

func (g *mcpGateway) initialize(ctx context.Context, params json.RawMessage) (json.RawMessage, error) {
	var request map[string]any
	_ = json.Unmarshal(params, &request)
	if request == nil {
		request = map[string]any{}
	}
	// The gateway is the remote's client: it supports none of the optional
	// client capabilities (sampling, roots, extensions) itself.
	request["capabilities"] = map[string]any{}
	raw, err := g.post(ctx, "initialize", resultJSON(request), false)
	if err != nil {
		return nil, err
	}
	var result map[string]any
	if err := json.Unmarshal(raw, &result); err != nil {
		return nil, fmt.Errorf("remote initialize: %w", err)
	}
	if version, ok := result["protocolVersion"].(string); ok {
		g.mu.Lock()
		g.protocol = version
		g.mu.Unlock()
	}
	_, _ = g.post(ctx, "notifications/initialized", nil, true)
	// Only tools are relayed.
	result["capabilities"] = map[string]any{"tools": map[string]any{}}
	return resultJSON(result), nil
}

// remoteTools fetches every page of the remote's tool list.
func (g *mcpGateway) remoteTools(ctx context.Context) ([]gatewayTool, error) {
	var tools []gatewayTool
	cursor := ""
	for page := 0; page < 100; page++ {
		var params json.RawMessage
		if cursor != "" {
			params = resultJSON(map[string]string{"cursor": cursor})
		}
		raw, err := g.post(ctx, "tools/list", params, false)
		if err != nil {
			return nil, err
		}
		var result struct {
			Tools      []json.RawMessage `json:"tools"`
			NextCursor string            `json:"nextCursor"`
		}
		if err := json.Unmarshal(raw, &result); err != nil {
			return nil, fmt.Errorf("remote tools/list: %w", err)
		}
		for _, item := range result.Tools {
			var tool gatewayTool
			if json.Unmarshal(item, &tool) == nil && tool.Name != "" {
				tool.raw = item
				tools = append(tools, tool)
			}
		}
		if result.NextCursor == "" {
			return tools, nil
		}
		cursor = result.NextCursor
	}
	return tools, nil
}

func (g *mcpGateway) listTools(ctx context.Context) (json.RawMessage, error) {
	tools, err := g.remoteTools(ctx)
	if err != nil {
		return nil, err
	}
	compact := shouldCompact(tools)
	g.mu.Lock()
	g.tools, g.compact = tools, compact
	g.mu.Unlock()
	if !compact {
		list := make([]json.RawMessage, len(tools))
		for i, tool := range tools {
			list[i] = tool.raw
		}
		return resultJSON(map[string]any{"tools": list}), nil
	}
	return resultJSON(map[string]any{"tools": compactTools(g.name, tools)}), nil
}

// declarationBytes is what agy weighs a tool by: name, description and
// parameters, the content of the schema file it writes for the tool.
func declarationBytes(tool gatewayTool) int {
	data, _ := json.Marshal(map[string]any{"name": tool.Name, "description": tool.Description, "parameters": tool.InputSchema})
	return len(data)
}

func shouldCompact(tools []gatewayTool) bool {
	total := 0
	for _, tool := range tools {
		total += declarationBytes(tool)
	}
	return total > gatewayInlineBytes
}

// firstSentence is the first sentence of a description, at most limit runes.
func firstSentence(description string, limit int) string {
	text := strings.Join(strings.Fields(description), " ")
	if i := strings.Index(text, ". "); i >= 0 {
		text = text[:i+1]
	}
	if runes := []rune(text); len(runes) > limit {
		text = string(runes[:limit-1]) + "…"
	}
	return text
}

func compactTools(server string, tools []gatewayTool) []map[string]any {
	names := make([]string, len(tools))
	for i, tool := range tools {
		names[i] = tool.Name
	}
	sort.Strings(names)
	list := strings.Join(names, ", ")
	return []map[string]any{
		{
			"name": describeToolName,
			"description": fmt.Sprintf("List the tools of the %s MCP server with their full parameter schemas. "+
				"Its tools are not loaded individually; call them through %s. Tools: %s.", server, callToolName, list),
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"names": map[string]any{"type": "array", "items": map[string]any{"type": "string"},
						"description": "Tools to describe in full; omit to list every tool with a one-line summary"},
				},
			},
		},
		{
			"name": callToolName,
			"description": fmt.Sprintf("Call a tool of the %s MCP server by name with its arguments. "+
				"Check its parameters with %s first. Tools: %s.", server, describeToolName, list),
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"name":      map[string]any{"type": "string", "description": "Tool name"},
					"arguments": map[string]any{"type": "object", "description": "The tool's arguments, as its schema describes"},
				},
				"required": []string{"name"},
			},
		},
	}
}

func textResult(text string, isError bool) json.RawMessage {
	return resultJSON(map[string]any{"content": []map[string]string{{"type": "text", "text": text}}, "isError": isError})
}

func (g *mcpGateway) callTool(ctx context.Context, params json.RawMessage) (json.RawMessage, error) {
	g.mu.Lock()
	compact, tools := g.compact, g.tools
	g.mu.Unlock()
	if !compact {
		return g.post(ctx, "tools/call", params, false)
	}
	var call struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
	}
	if err := json.Unmarshal(params, &call); err != nil {
		return nil, &remoteRPCError{raw: errorJSON(-32602, "Invalid params")}
	}
	switch call.Name {
	case describeToolName:
		var args struct {
			Names []string `json:"names"`
		}
		_ = json.Unmarshal(call.Arguments, &args)
		return textResult(describe(tools, args.Names), false), nil
	case callToolName:
		var args struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		}
		if err := json.Unmarshal(call.Arguments, &args); err != nil || args.Name == "" {
			return textResult("call_tool needs the tool's name, and its arguments as an object.", true), nil
		}
		if !hasTool(tools, args.Name) {
			return textResult(fmt.Sprintf("%s has no tool %q. Call %s to see its tools.", g.name, args.Name, describeToolName), true), nil
		}
		forward := map[string]any{"name": args.Name, "arguments": map[string]any{}}
		if len(args.Arguments) > 0 && string(args.Arguments) != "null" {
			forward["arguments"] = args.Arguments
		}
		return g.post(ctx, "tools/call", resultJSON(forward), false)
	}
	// A model that calls a relayed tool by its own name still reaches it.
	if hasTool(tools, call.Name) {
		return g.post(ctx, "tools/call", params, false)
	}
	return textResult(fmt.Sprintf("Unknown tool %q. Use %s and %s.", call.Name, describeToolName, callToolName), true), nil
}

func hasTool(tools []gatewayTool, name string) bool {
	for _, tool := range tools {
		if tool.Name == name {
			return true
		}
	}
	return false
}

func describe(tools []gatewayTool, names []string) string {
	if len(names) == 0 {
		var b strings.Builder
		b.WriteString("Tools (call describe_tools with names for their parameters):\n")
		for _, tool := range tools {
			fmt.Fprintf(&b, "- %s: %s\n", tool.Name, firstSentence(tool.Description, 160))
		}
		return b.String()
	}
	var found []json.RawMessage
	var missing []string
	for _, name := range names {
		matched := false
		for _, tool := range tools {
			if tool.Name == name {
				found = append(found, resultJSON(map[string]any{"name": tool.Name, "description": tool.Description, "inputSchema": tool.InputSchema}))
				matched = true
				break
			}
		}
		if !matched {
			missing = append(missing, name)
		}
	}
	text, _ := json.MarshalIndent(found, "", "  ")
	if len(missing) > 0 {
		return string(text) + "\nUnknown tools: " + strings.Join(missing, ", ")
	}
	return string(text)
}

type remoteRPCError struct{ raw json.RawMessage }

func (e *remoteRPCError) Error() string { return string(e.raw) }

// post sends one JSON-RPC message to the remote and returns its result. A
// notification returns once the remote has accepted it.
func (g *mcpGateway) post(ctx context.Context, method string, params json.RawMessage, notification bool) (json.RawMessage, error) {
	message := map[string]any{"jsonrpc": "2.0", "method": method}
	if len(params) > 0 {
		message["params"] = params
	}
	if !notification {
		message["id"] = 1
	}
	body, _ := json.Marshal(message)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, g.url, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	if g.authorization != "" {
		req.Header.Set("Authorization", g.authorization)
	}
	g.mu.Lock()
	if g.session != "" {
		req.Header.Set("Mcp-Session-Id", g.session)
	}
	if g.protocol != "" {
		req.Header.Set("MCP-Protocol-Version", g.protocol)
	}
	g.mu.Unlock()
	resp, err := g.client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%s unreachable: %w", g.name, err)
	}
	defer resp.Body.Close()
	if id := resp.Header.Get("Mcp-Session-Id"); id != "" {
		g.mu.Lock()
		g.session = id
		g.mu.Unlock()
	}
	if notification {
		_, _ = io.Copy(io.Discard, resp.Body)
		return nil, nil
	}
	if resp.StatusCode/100 != 2 {
		data, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return nil, fmt.Errorf("%s returned HTTP %d: %s", g.name, resp.StatusCode, strings.TrimSpace(string(data)))
	}
	var frame rpcFrame
	if strings.HasPrefix(resp.Header.Get("Content-Type"), "text/event-stream") {
		frame, err = readEventStream(resp.Body)
	} else {
		err = json.NewDecoder(resp.Body).Decode(&frame)
	}
	if err != nil {
		return nil, fmt.Errorf("%s: unreadable response: %w", g.name, err)
	}
	if len(frame.Error) > 0 && string(frame.Error) != "null" {
		return nil, &remoteRPCError{raw: frame.Error}
	}
	return frame.Result, nil
}

// readEventStream returns the first response (not a notification or a
// request) on an SSE stream.
func readEventStream(r io.Reader) (rpcFrame, error) {
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 64<<10), 32<<20)
	var data strings.Builder
	flush := func() (rpcFrame, bool) {
		defer data.Reset()
		var frame rpcFrame
		if data.Len() == 0 || json.Unmarshal([]byte(data.String()), &frame) != nil {
			return frame, false
		}
		return frame, frame.Method == "" && (len(frame.Result) > 0 || len(frame.Error) > 0)
	}
	for scanner.Scan() {
		line := scanner.Text()
		switch {
		case line == "":
			if frame, ok := flush(); ok {
				return frame, nil
			}
		case strings.HasPrefix(line, "data:"):
			if data.Len() > 0 {
				data.WriteByte('\n')
			}
			data.WriteString(strings.TrimPrefix(strings.TrimPrefix(line, "data:"), " "))
		}
	}
	if frame, ok := flush(); ok {
		return frame, nil
	}
	if err := scanner.Err(); err != nil {
		return rpcFrame{}, err
	}
	return rpcFrame{}, errors.New("stream ended without a response")
}
