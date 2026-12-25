package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os/exec"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// A turn runs on its own `codex app-server` child, because `codex exec` cannot
// take another message while it works. The child lives for that one turn: it
// starts with the turn's credentials in its environment, and is closed once
// the turn ends. Its notifications are rewritten as `codex exec --json` events
// (see execItem), so everything downstream reads one protocol.
//
// Verified on codex-cli 0.180.0:
//   - turn/steer adds a message to the running turn; the model reads it after
//     the step at hand, and a userMessage item carrying clientUserMessageId
//     marks that moment.
//   - Turns of subagents report on the same connection, so notifications of
//     other threads are dropped.
//   - turn/interrupt can leave the running command alive, and so does killing
//     app-server right away; closing its stdin and waiting ends both.

// appTurn is set on inputs that run through app-server. The exec form of the
// turn stays in codexInput.Args; its `-c` overrides are shared.
type appTurn struct {
	SessionID string
	ThreadID  string // resumed thread; "" starts a new one
	Model     string
	Sandbox   string
	Effort    string
	AddDirs   []string
}

func newAppTurn(req *openai.ChatCompletionRequest, model, threadID string) *appTurn {
	turn := &appTurn{SessionID: req.SessionID, ThreadID: threadID, Effort: req.Effort, AddDirs: req.AddDirs}
	if model != "" {
		turn.Model = stripPrefix(model)
	}
	switch req.PermissionMode {
	case "", "bypassPermissions", "bypass":
		turn.Sandbox = "danger-full-access"
	case "full-auto", "full_auto", "auto", "workspace_write":
		turn.Sandbox = "workspace-write"
	case "readonly":
		turn.Sandbox = "read-only"
	default:
		turn.Sandbox = req.PermissionMode
	}
	return turn
}

// appServerArgs keeps the exec turn's `-c` overrides. The system prompt goes
// with the thread instead: other local users can read a command line.
func appServerArgs(input codexInput) []string {
	args := []string{"app-server"}
	for i := 0; i+1 < len(input.Args); i++ {
		if input.Args[i] != "-c" {
			continue
		}
		i++
		if !strings.HasPrefix(input.Args[i], "developer_instructions=") {
			args = append(args, "-c", input.Args[i])
		}
	}
	var dirs []string
	for _, dir := range input.App.AddDirs {
		if dir != "" {
			dirs = append(dirs, dir)
		}
	}
	if len(dirs) > 0 {
		args = append(args, "-c", "sandbox_workspace_write.writable_roots="+tomlArray(dirs))
	}
	return args
}

const (
	// appCloseGrace is how long app-server may take to exit after its stdin
	// closed; it stops the turn's commands on the way out.
	appCloseGrace = 5 * time.Second
	steerTimeout  = 10 * time.Second
	// steeredEvent reports, in the exec event stream, that the model has read
	// a steered message; item.id is the caller's steer id.
	steeredEvent = "coreman.steered"
)

var (
	errNoTurn    = errors.New("no running turn for this session")
	errAppClosed = errors.New("codex app-server exited")
)

type appMessage struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
}

type appRun struct {
	cmd   *exec.Cmd
	stdin io.WriteCloser
	lines chan string

	writeMu sync.Mutex

	mu       sync.Mutex
	nextID   int
	pending  map[string]chan appMessage
	thread   string
	turn     string // id of the running turn; "" before it starts and after it ends
	aborting bool
	steered  map[string]bool // steer id → read by the model
	usage    *codexUsage

	turnDone chan struct{} // closed when the main turn has completed
	exited   chan struct{} // closed when stdout ended
	reaped   chan struct{} // closed when the child was waited for
}

var (
	appRunsMu sync.Mutex
	// appRuns finds the run of a child process; appTurns the one whose turn is
	// running in a session.
	appRuns  = map[*exec.Cmd]*appRun{}
	appTurns = map[string]*appRun{}
)

func appRunOf(cmd *exec.Cmd) *appRun {
	appRunsMu.Lock()
	defer appRunsMu.Unlock()
	return appRuns[cmd]
}

// launchAppTurn has launchCodex's contract: exec-style JSONL lines, closed once
// the child was reaped.
func launchAppTurn(input codexInput, workingDir string, envExtra map[string]string) (*exec.Cmd, <-chan string, func() error, func() string, error) {
	cmd := exec.Command("codex", appServerArgs(input)...)
	proc.SetNewProcessGroup(cmd)
	cmd.Env = cleanEnv(envExtra)
	for key, value := range input.Env {
		cmd.Env = append(cmd.Env, key+"="+value)
	}
	if workingDir != "" {
		cmd.Dir = workingDir
	}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, nil, nil, nil, fmt.Errorf("failed to create stdin pipe: %v", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, nil, nil, nil, fmt.Errorf("failed to create stdout pipe: %v", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, nil, nil, nil, fmt.Errorf("failed to create stderr pipe: %v", err)
	}
	run := &appRun{
		cmd: cmd, stdin: stdin, lines: make(chan string, 128),
		pending: map[string]chan appMessage{}, steered: map[string]bool{},
		turnDone: make(chan struct{}), exited: make(chan struct{}), reaped: make(chan struct{}),
	}
	// SIGINT would end app-server at once and leave its command running.
	if err := proc.StartWith(cmd, run.interrupt); err != nil {
		return nil, nil, nil, nil, fmt.Errorf("failed to start codex: %v", err)
	}
	stderr, stderrDone := tailStderr(stderrPipe, envExtra)
	appRunsMu.Lock()
	appRuns[cmd] = run
	appRunsMu.Unlock()

	go run.read(stdout)
	var waitErrVal error // written once, before close(run.reaped)
	go func() {
		defer close(run.lines) // last: lines closes only after the child was reaped
		err := run.drive(input, workingDir)
		if err != nil && !errors.Is(err, errAppClosed) {
			// Zero-output failures are classified by stderr, as with exec.
			stderr.add(openai.RedactCollaborationToken(err.Error(), envExtra))
		}
		run.closeStdin()
		select {
		case <-run.exited:
		case <-time.After(appCloseGrace):
			log.Printf("codex app-server still running %s after its turn, killing it", appCloseGrace)
			proc.KillGroup(cmd)
			<-run.exited
		}
		stderrDone.Wait()
		werr := proc.Wait(cmd)
		if werr != nil {
			log.Printf("codex command error: %v", werr)
		}
		if err == nil || errors.Is(err, errAppClosed) {
			err = werr
		}
		appRunsMu.Lock()
		delete(appRuns, cmd)
		appRunsMu.Unlock()
		waitErrVal = err
		close(run.reaped)
	}()

	waitErr := func() error {
		<-run.reaped
		return waitErrVal
	}
	stderrTail := func() string {
		<-run.reaped
		return stderr.String()
	}
	return cmd, run.lines, waitErr, stderrTail, nil
}

// drive runs the turn and returns once it has ended. An error means it never
// started.
func (r *appRun) drive(input codexInput, workingDir string) error {
	ctx := context.Background()
	if _, err := r.call(ctx, "initialize", map[string]any{
		"clientInfo":   map[string]string{"name": "coreman-relay-codex", "version": version},
		"capabilities": map[string]bool{"experimentalApi": true},
	}); err != nil {
		return err
	}
	if err := r.write(appMessage{Method: "initialized"}); err != nil {
		return err
	}
	thread := map[string]any{
		"approvalPolicy":        "never",
		"sandbox":               input.App.Sandbox,
		"developerInstructions": input.SystemPrompt,
	}
	if workingDir != "" {
		thread["cwd"] = workingDir
	}
	if input.App.Model != "" {
		thread["model"] = input.App.Model
	}
	method := "thread/start"
	if input.App.ThreadID != "" {
		method = "thread/resume"
		thread["threadId"] = input.App.ThreadID
		thread["excludeTurns"] = true
	}
	raw, err := r.call(ctx, method, thread)
	if err != nil {
		return err
	}
	var started struct {
		Thread struct {
			ID string `json:"id"`
		} `json:"thread"`
	}
	if json.Unmarshal(raw, &started) != nil || started.Thread.ID == "" {
		return fmt.Errorf("%s returned no thread", method)
	}
	r.mu.Lock()
	r.thread = started.Thread.ID
	r.mu.Unlock()
	r.emit(map[string]any{"type": "thread.started", "thread_id": started.Thread.ID})

	content := []map[string]string{{"type": "text", "text": input.Stdin}}
	for _, path := range input.ImagePath {
		content = append(content, map[string]string{"type": "localImage", "path": path})
	}
	turn := map[string]any{"threadId": started.Thread.ID, "input": content}
	if input.App.Effort != "" {
		turn["effort"] = input.App.Effort
	}
	raw, err = r.call(ctx, "turn/start", turn)
	if err != nil {
		if !errors.Is(err, errAppClosed) {
			r.emit(map[string]any{"type": "turn.failed", "message": err.Error()})
		}
		return nil // the thread is there, so this is a failed turn, not a silent one
	}
	var begun struct {
		Turn struct {
			ID string `json:"id"`
		} `json:"turn"`
	}
	_ = json.Unmarshal(raw, &begun)
	r.begin(input.App.SessionID, begun.Turn.ID)
	select {
	case <-r.turnDone:
	case <-r.exited:
	}
	r.end(input.App.SessionID)
	return nil
}

// begin opens the turn to steering, and stops it when the client left while it
// was starting.
func (r *appRun) begin(sessionID, turnID string) {
	r.mu.Lock()
	r.turn = turnID
	aborting := r.aborting
	r.mu.Unlock()
	if aborting {
		r.interrupt()
	}
	if sessionID != "" {
		appRunsMu.Lock()
		appTurns[sessionID] = r
		appRunsMu.Unlock()
	}
}

func (r *appRun) end(sessionID string) {
	r.mu.Lock()
	r.turn = ""
	r.mu.Unlock()
	appRunsMu.Lock()
	if appTurns[sessionID] == r {
		delete(appTurns, sessionID)
	}
	appRunsMu.Unlock()
}

// interrupt stops the turn. The interrupted turn still completes, with the
// usage it spent, and the child then closes as after any turn.
func (r *appRun) interrupt() {
	r.mu.Lock()
	r.aborting = true
	thread, turn := r.thread, r.turn
	r.mu.Unlock()
	if turn == "" {
		return // begin interrupts it, or it has already ended
	}
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
		defer cancel()
		if _, err := r.call(ctx, "turn/interrupt", map[string]string{"threadId": thread, "turnId": turn}); err != nil {
			log.Printf("codex turn/interrupt failed: %v", err)
		}
	}()
}

func (r *appRun) closeStdin() {
	r.writeMu.Lock()
	defer r.writeMu.Unlock()
	_ = r.stdin.Close()
}

// interruptCodex asks a turn to stop so its usage can still be collected.
func interruptCodex(cmd *exec.Cmd) {
	if run := appRunOf(cmd); run != nil {
		run.interrupt()
		return
	}
	proc.InterruptGroup(cmd)
}

// killCodex ends a child now. app-server first gets its stdin closed: killed
// outright it leaves the command it was running behind.
func killCodex(cmd *exec.Cmd) {
	if run := appRunOf(cmd); run != nil {
		run.closeStdin()
		select {
		case <-run.reaped:
			return
		case <-time.After(appCloseGrace):
		}
	}
	proc.KillGroup(cmd)
}

// steer hands one more user message to the turn running in a session. Asking
// again with the same id never adds the message twice.
func steer(sessionID, steerID, text string) error {
	appRunsMu.Lock()
	run := appTurns[sessionID]
	appRunsMu.Unlock()
	if run == nil {
		return errNoTurn
	}
	run.mu.Lock()
	thread, turn := run.thread, run.turn
	_, known := run.steered[steerID]
	if turn != "" && !known {
		run.steered[steerID] = false
	}
	run.mu.Unlock()
	if turn == "" {
		return errNoTurn
	}
	if known {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
	defer cancel()
	_, err := run.call(ctx, "turn/steer", map[string]any{
		"threadId": thread, "expectedTurnId": turn, "clientUserMessageId": steerID,
		"input": []map[string]string{{"type": "text", "text": text}},
	})
	// Without an answer the message may still have arrived: only a refusal
	// lets the same id be sent again.
	if err != nil && !errors.Is(err, context.DeadlineExceeded) {
		run.mu.Lock()
		delete(run.steered, steerID)
		run.mu.Unlock()
	}
	return err
}

func (r *appRun) write(msg appMessage) error {
	line, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	r.writeMu.Lock()
	defer r.writeMu.Unlock()
	if _, err := r.stdin.Write(append(line, '\n')); err != nil {
		return errAppClosed
	}
	return nil
}

func (r *appRun) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	raw, err := json.Marshal(params)
	if err != nil {
		return nil, err
	}
	reply := make(chan appMessage, 1)
	r.mu.Lock()
	r.nextID++
	id := fmt.Sprint(r.nextID)
	r.pending[id] = reply
	r.mu.Unlock()
	defer func() {
		r.mu.Lock()
		delete(r.pending, id)
		r.mu.Unlock()
	}()
	if err := r.write(appMessage{ID: json.RawMessage(id), Method: method, Params: raw}); err != nil {
		return nil, err
	}
	select {
	case msg := <-reply:
		if len(msg.Error) > 0 {
			var failure struct {
				Message string `json:"message"`
			}
			if json.Unmarshal(msg.Error, &failure) != nil || failure.Message == "" {
				failure.Message = string(msg.Error)
			}
			return nil, fmt.Errorf("%s: %s", method, failure.Message)
		}
		return msg.Result, nil
	case <-r.exited:
		return nil, errAppClosed
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// read dispatches everything app-server says until its stdout ends.
func (r *appRun) read(stdout io.Reader) {
	defer close(r.exited)
	s := bufio.NewScanner(stdout)
	// Generated images travel inline as base64.
	s.Buffer(make([]byte, 0, 64*1024), 64*1024*1024)
	for s.Scan() {
		var msg appMessage
		if json.Unmarshal(s.Bytes(), &msg) != nil {
			continue
		}
		switch {
		case msg.Method == "":
			r.mu.Lock()
			reply := r.pending[string(msg.ID)]
			delete(r.pending, string(msg.ID))
			r.mu.Unlock()
			if reply != nil {
				reply <- msg
			}
		case len(msg.ID) > 0:
			r.refuse(msg)
		default:
			r.notify(msg)
		}
	}
	if err := s.Err(); err != nil {
		log.Printf("WARNING: codex app-server stdout scan aborted: %v (remaining output lost)", err)
		io.Copy(io.Discard, stdout) //nolint:errcheck // keep the child from blocking on a full pipe
	}
}

// refuse answers a request app-server makes of its client. Nobody is there to
// approve or fill in anything, and an unanswered request would hold the turn.
func (r *appRun) refuse(msg appMessage) {
	reply := appMessage{ID: msg.ID}
	if msg.Method == "mcpServer/elicitation/request" {
		reply.Result = json.RawMessage(`{"action":"cancel"}`)
	} else {
		reply.Error = json.RawMessage(`{"code":-32601,"message":"not supported by this client"}`)
	}
	if err := r.write(reply); err != nil {
		log.Printf("codex request %s could not be answered: %v", msg.Method, err)
	}
}

type appNotice struct {
	ThreadID string  `json:"threadId"`
	Item     appItem `json:"item"`
	Turn     struct {
		Status string        `json:"status"`
		Error  *appTurnError `json:"error"`
	} `json:"turn"`
	Error     *appTurnError `json:"error"`
	WillRetry bool          `json:"willRetry"`
	Plan      []struct {
		Step   string `json:"step"`
		Status string `json:"status"`
	} `json:"plan"`
	TokenUsage struct {
		Total struct {
			Input  int `json:"inputTokens"`
			Cached int `json:"cachedInputTokens"`
			Output int `json:"outputTokens"`
		} `json:"total"`
	} `json:"tokenUsage"`
}

type appTurnError struct {
	Message string  `json:"message"`
	Details *string `json:"additionalDetails"`
}

func (r *appRun) notify(msg appMessage) {
	switch msg.Method {
	case "item/started", "item/completed", "turn/plan/updated", "thread/tokenUsage/updated", "error", "turn/completed":
	default:
		return // deltas, status changes, account updates
	}
	var n appNotice
	if err := json.Unmarshal(msg.Params, &n); err != nil {
		log.Printf("[CODEX PARSE ERR] %s: %v", msg.Method, err)
		return
	}
	r.mu.Lock()
	main := n.ThreadID == r.thread
	r.mu.Unlock()
	if !main {
		return // a subagent's own thread
	}
	switch msg.Method {
	case "item/started", "item/completed":
		if n.Item.Type == "userMessage" {
			r.markRead(n.Item.ClientID)
			return
		}
		if item := n.Item.execItem(); item != nil {
			r.emit(map[string]any{"type": strings.Replace(msg.Method, "/", ".", 1), "item": item})
		}
	case "turn/plan/updated":
		items := make([]map[string]any, 0, len(n.Plan))
		for _, step := range n.Plan {
			items = append(items, map[string]any{"text": step.Step, "completed": step.Status == "completed"})
		}
		r.emit(map[string]any{"type": "item.updated", "item": map[string]any{"id": "plan", "type": "todo_list", "items": items}})
	case "thread/tokenUsage/updated":
		total := n.TokenUsage.Total
		r.mu.Lock()
		r.usage = &codexUsage{InputTokens: total.Input, CachedInputTokens: total.Cached, OutputTokens: total.Output}
		r.mu.Unlock()
	case "error":
		// A final error also ends the turn, which reports it.
		if n.WillRetry && n.Error != nil {
			log.Printf("[CODEX RETRY] %s", n.Error.text())
		}
	case "turn/completed":
		r.completed(n)
	}
}

func (e *appTurnError) text() string {
	if e.Details != nil && *e.Details != "" && !strings.Contains(e.Message, *e.Details) {
		return e.Message + " (" + *e.Details + ")"
	}
	return e.Message
}

// markRead reports a steered message the model has now read, once.
func (r *appRun) markRead(steerID string) {
	r.mu.Lock()
	read, known := r.steered[steerID]
	if known {
		r.steered[steerID] = true
	}
	r.mu.Unlock()
	if known && !read {
		r.emit(map[string]any{"type": steeredEvent, "item": map[string]string{"id": steerID}})
	}
}

func (r *appRun) completed(n appNotice) {
	r.mu.Lock()
	usage, aborting := r.usage, r.aborting
	r.turn = ""
	r.mu.Unlock()
	event := map[string]any{"type": "turn.completed"}
	if usage != nil {
		event["usage"] = usage
	}
	if n.Turn.Status != "completed" && !aborting {
		message := "turn " + n.Turn.Status
		if n.Turn.Error != nil {
			message = n.Turn.Error.text()
		}
		event["type"], event["message"] = "turn.failed", message
	}
	r.emit(event)
	select {
	case <-r.turnDone:
	default:
		close(r.turnDone)
	}
}

func (r *appRun) emit(event any) {
	line, err := json.Marshal(event)
	if err != nil {
		log.Printf("codex event not encodable: %v", err)
		return
	}
	r.lines <- string(line)
}

// appItem is an app-server thread item, with the fields execItem carries over.
type appItem struct {
	ID               string          `json:"id"`
	Type             string          `json:"type"`
	ClientID         string          `json:"clientId"`
	Text             string          `json:"text"`
	Summary          []string        `json:"summary"`
	Command          string          `json:"command"`
	AggregatedOutput *string         `json:"aggregatedOutput"`
	ExitCode         *int            `json:"exitCode"`
	Status           string          `json:"status"`
	Server           string          `json:"server"`
	Tool             string          `json:"tool"`
	Arguments        json.RawMessage `json:"arguments"`
	Result           json.RawMessage `json:"result"`
	Error            json.RawMessage `json:"error"`
	Query            string          `json:"query"`
	Changes          []struct {
		Path string `json:"path"`
		Kind struct {
			Type string `json:"type"`
		} `json:"kind"`
	} `json:"changes"`
	Prompt            string   `json:"prompt"`
	ReceiverThreadIDs []string `json:"receiverThreadIds"`
}

// execItem is the item as `codex exec --json` writes it; nil for the types
// exec leaves out.
func (i *appItem) execItem() map[string]any {
	item := map[string]any{"id": i.ID, "status": snakeCase(i.Status)}
	switch i.Type {
	case "agentMessage":
		item["type"], item["text"] = "agent_message", i.Text
	case "reasoning":
		item["type"], item["text"] = "reasoning", strings.Join(i.Summary, "\n\n")
	case "commandExecution":
		item["type"], item["command"], item["exit_code"] = "command_execution", i.Command, i.ExitCode
		if i.AggregatedOutput != nil {
			item["aggregated_output"] = *i.AggregatedOutput
		}
	case "fileChange":
		// The diffs stay behind: exec lists only paths, and they can be huge.
		changes := make([]map[string]string, 0, len(i.Changes))
		for _, change := range i.Changes {
			changes = append(changes, map[string]string{"path": change.Path, "kind": change.Kind.Type})
		}
		item["type"], item["changes"] = "file_change", changes
	case "mcpToolCall":
		item["type"], item["server"], item["tool"] = "mcp_tool_call", i.Server, i.Tool
		for key, value := range map[string]json.RawMessage{"arguments": i.Arguments, "result": i.Result, "error": i.Error} {
			if len(value) > 0 {
				item[key] = value
			}
		}
	case "webSearch":
		item["type"], item["query"] = "web_search", i.Query
	case "collabAgentToolCall":
		item["type"], item["tool"], item["prompt"], item["receiver_thread_ids"] = "collab_tool_call", snakeCase(i.Tool), i.Prompt, i.ReceiverThreadIDs
	default:
		return nil
	}
	return item
}

// snakeCase turns app-server's enum spelling (inProgress) into exec's (in_progress).
func snakeCase(s string) string {
	var b strings.Builder
	for _, c := range s {
		if c >= 'A' && c <= 'Z' {
			b.WriteByte('_')
			c += 'a' - 'A'
		}
		b.WriteRune(c)
	}
	return b.String()
}
