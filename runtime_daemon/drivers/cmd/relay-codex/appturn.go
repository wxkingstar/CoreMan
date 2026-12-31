package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os/exec"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// A turn runs through `codex app-server`, because `codex exec` cannot take
// another message while it works. Its notifications are rewritten as `codex
// exec --json` events (see execItem), so everything downstream reads one
// protocol.
//
// Verified on codex-cli 0.180.0:
//   - turn/steer adds a message to the running turn; the model reads it after
//     the step at hand, and a userMessage item carrying clientUserMessageId
//     marks that moment.
//   - Turns of subagents report on the same connection, so notifications of
//     other threads are dropped.
//   - turn/interrupt can leave the running command alive, and so does killing
//     app-server right away; closing its stdin and waiting ends both.

// appTurn is set on inputs that run through app-server.
type appTurn struct {
	SessionID string
	ThreadID  string // resumed thread; "" starts a new one
	Model     string
	Sandbox   string
	Effort    string
	Config    map[string]any // threadConfig
	TempDir   string
	Scope     string // who and what a kept process may serve, see turnScope; "" for nobody
}

func newAppTurn(req *openai.ChatCompletionRequest, model, threadID string, mounts []platformMCP, skills []codexMCP, literals map[string]string) *appTurn {
	turn := &appTurn{SessionID: req.SessionID, ThreadID: threadID, Effort: req.Effort, TempDir: req.EnvVars["TMPDIR"]}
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
	turn.Config = threadConfig(req, mounts, skills, literals, threadID)
	if req.ManagedAssistant {
		// app-server has no --ignore-user-config / --ignore-rules. The sandbox
		// of an assistant starts with an empty CODEX_HOME and working
		// directory, so there is nothing to ignore; and it ends with the turn,
		// so the process is not kept.
		for key, value := range map[string]any{"web_search": "disabled", "features.hooks": false, "features.plugins": false, "features.apps": false} {
			turn.Config[key] = value
		}
		return turn
	}
	turn.Scope = turnScope(req, turn)
	return turn
}

const (
	steerTimeout = 10 * time.Second
	// steeredEvent reports, in the exec event stream, that the model has read
	// a steered message; item.id is the caller's steer id.
	steeredEvent = "coreman.steered"
)

var (
	errNoTurn = errors.New("no running turn for this session")
	// errNotSwitched: a kept process may still hold the previous turn's
	// credentials for the thread.
	errNotSwitched = errors.New("codex app-server kept the thread's previous configuration")
)

// appRun is one turn on an appProc.
type appRun struct {
	uploads string // where attachments of the session are written
	private bool   // a personal turn: its failure text stays out of the log

	emitMu sync.Mutex
	closed bool // lines is closed
	lines  chan string

	mu       sync.Mutex
	proc     *appProc // nil once the turn has let go of it
	killed   bool
	thread   string
	turn     string // id of the running turn; "" before it starts and after it ends
	aborting bool
	finished bool            // the turn completed normally
	steered  map[string]bool // steer id → read by the model
	usage    *codexUsage
	commands map[string]bool // commands still running
	agents   bool            // the turn dealt with subagents

	turnDone chan struct{} // closed when the main turn has completed
	done     chan struct{} // closed when the turn is over and its process closed or kept
	err      error         // written once, before close(done)
	stderr   string        // likewise
}

var (
	appRunsMu sync.Mutex
	// appRuns finds the run behind a launchCodex handle; appTurns the one whose
	// turn is running in a session.
	appRuns  = map[*exec.Cmd]*appRun{}
	appTurns = map[string]*appRun{}
)

func appRunOf(cmd *exec.Cmd) *appRun {
	appRunsMu.Lock()
	defer appRunsMu.Unlock()
	return appRuns[cmd]
}

// launchAppTurn has launchCodex's contract: exec-style JSONL lines, closed once
// the child was reaped or put aside for the session's next turn. The returned
// Cmd is only a handle for this turn; no process is behind it.
func launchAppTurn(input codexInput, workingDir string, envExtra map[string]string) (*exec.Cmd, <-chan string, func() error, func() string, error) {
	run := &appRun{
		uploads: resolveCodexUploadDir(workingDir, sessionStore.AbsDir(), input.App.SessionID),
		lines:   make(chan string, 128), steered: map[string]bool{}, commands: map[string]bool{},
		private:  openai.PersonalPrivate(envExtra),
		turnDone: make(chan struct{}), done: make(chan struct{}),
	}
	p := takeWarm(input.App, workingDir)
	kept := p != nil
	if kept {
		p.serve(run, envExtra)
	} else {
		var err error
		if p, err = startAppProc(run, workingDir, input.App.TempDir, envExtra); err != nil {
			return nil, nil, nil, nil, err
		}
	}
	run.mu.Lock()
	run.proc = p
	run.mu.Unlock()
	handle := &exec.Cmd{}
	appRunsMu.Lock()
	appRuns[handle] = run
	appRunsMu.Unlock()

	go func() {
		defer run.closeLines() // last
		err := run.drive(p, kept, input, workingDir)
		if err != nil && kept {
			// The turn has not started, so a new process can still take it.
			log.Printf("kept codex app-server could not take the turn, starting a new one session_id=%s: %s", input.App.SessionID, openai.FailureForLog(err.Error(), run.private))
			p.close()
			if p, err = run.restart(input, workingDir, envExtra); p != nil {
				err = run.drive(p, false, input, workingDir)
			}
		}
		if p != nil {
			if err != nil && !errors.Is(err, errAppClosed) {
				// Zero-output failures are classified by stderr, as with exec.
				p.stderr.add(openai.RedactCollaborationToken(err.Error(), envExtra))
			}
			if err != nil || !keepWarm(p, run, input.App) {
				p.close()
				if err == nil || errors.Is(err, errAppClosed) {
					err = p.waitErr
				}
				run.stderr = p.stderr.String()
			}
		}
		appRunsMu.Lock()
		delete(appRuns, handle)
		appRunsMu.Unlock()
		run.err = err
		close(run.done)
	}()

	waitErr := func() error {
		<-run.done
		return run.err
	}
	stderrTail := func() string {
		<-run.done
		return run.stderr
	}
	return handle, run.lines, waitErr, stderrTail, nil
}

// restart moves a turn that has not started to a new process; nil when that
// failed or the turn was killed meanwhile.
func (r *appRun) restart(input codexInput, workingDir string, envExtra map[string]string) (*appProc, error) {
	p, err := startAppProc(r, workingDir, input.App.TempDir, envExtra)
	if err != nil {
		return nil, err
	}
	r.mu.Lock()
	killed := r.killed
	r.proc = p
	r.mu.Unlock()
	if killed {
		p.close()
		return nil, errAppClosed
	}
	return p, nil
}

// drive runs the turn on p and returns once it has ended. An error means it
// never started.
func (r *appRun) drive(p *appProc, kept bool, input codexInput, workingDir string) error {
	if !kept {
		if err := p.initialize(); err != nil {
			return err
		}
	}
	params := map[string]any{
		"approvalPolicy":        "never",
		"sandbox":               input.App.Sandbox,
		"developerInstructions": input.SystemPrompt,
		"config":                input.App.Config,
	}
	if workingDir != "" {
		params["cwd"] = workingDir
	}
	if input.App.Model != "" {
		params["model"] = input.App.Model
	}
	method := "thread/start"
	if input.App.ThreadID != "" {
		method = "thread/resume"
		params["threadId"] = input.App.ThreadID
		params["excludeTurns"] = true
	}
	raw, err := p.callWithin(startTimeout, method, params)
	if err != nil {
		return err
	}
	// Resuming a thread that is still loaded answers just the same but keeps
	// its old credentials. app-server announces the unloading before it answers.
	if kept && !p.wasUnloaded() {
		return errNotSwitched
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

	turn := map[string]any{"threadId": started.Thread.ID, "input": userInput(input.Stdin, input.ImagePath)}
	if input.App.Effort != "" {
		turn["effort"] = input.App.Effort
	}
	raw, err = p.callWithin(startTimeout, "turn/start", turn)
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
	case <-p.exited:
	}
	r.end(input.App.SessionID)
	return nil
}

func (p *appProc) wasUnloaded() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.unloaded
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
// usage it spent, and the child then closes.
func (r *appRun) interrupt() {
	r.mu.Lock()
	r.aborting = true
	p, thread, turn := r.proc, r.thread, r.turn
	r.mu.Unlock()
	if p == nil || turn == "" {
		return // begin interrupts it, or it has already ended
	}
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
		defer cancel()
		if _, err := p.call(ctx, "turn/interrupt", map[string]string{"threadId": thread, "turnId": turn}); err != nil {
			log.Printf("codex turn/interrupt failed: %v", err)
		}
	}()
}

// kill ends the turn's process now. A turn that has let go of its process is
// left alone: another turn may be on it.
func (r *appRun) kill() {
	r.mu.Lock()
	r.killed = true
	p := r.proc
	r.mu.Unlock()
	if p == nil {
		return
	}
	go p.close()
	// The caller drains the lines only after this returns.
	select {
	case <-r.done:
	case <-time.After(appCloseGrace):
	}
}

// release lets go of the process when the turn left nothing behind that could
// carry its credentials into the next one: it completed by itself, nobody is
// stopping it, every message was read, no command is still running and no
// subagent took part.
func (r *appRun) release() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.finished || r.aborting || r.killed || r.agents || len(r.commands) > 0 {
		return false
	}
	for _, read := range r.steered {
		if !read {
			return false // it comes again as a turn of its own
		}
	}
	r.proc = nil
	return true
}

// interruptCodex asks a turn to stop so its usage can still be collected.
func interruptCodex(cmd *exec.Cmd) {
	if run := appRunOf(cmd); run != nil {
		run.interrupt()
		return
	}
	proc.InterruptGroup(cmd)
}

// killCodex ends a turn's child now.
func killCodex(cmd *exec.Cmd) {
	if run := appRunOf(cmd); run != nil {
		run.kill()
		return
	}
	proc.KillGroup(cmd)
}

func userInput(text string, images []string) []map[string]string {
	input := []map[string]string{{"type": "text", "text": text}}
	for _, path := range images {
		input = append(input, map[string]string{"type": "localImage", "path": path})
	}
	return input
}

// steer hands one more user message to the turn running in a session. Asking
// again with the same id never adds the message twice.
func steer(sessionID, steerID string, msg openai.ChatMessage) error {
	appRunsMu.Lock()
	run := appTurns[sessionID]
	appRunsMu.Unlock()
	if run == nil {
		return errNoTurn
	}
	run.mu.Lock()
	p, thread, turn := run.proc, run.thread, run.turn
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
	text, images := lastUserMessage([]openai.ChatMessage{msg}, run.uploads)
	ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
	defer cancel()
	_, err := p.call(ctx, "turn/steer", map[string]any{
		"threadId": thread, "expectedTurnId": turn, "clientUserMessageId": steerID,
		"input": userInput(text, images),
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

type appTurnError struct {
	Message string          `json:"message"`
	Details *string         `json:"additionalDetails"`
	Info    json.RawMessage `json:"codexErrorInfo"`
}

// owns tells the turn's own thread from its subagents'.
func (r *appRun) owns(threadID string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	return threadID == r.thread
}

func (r *appRun) notify(method string, n appNotice) {
	switch method {
	case "item/started", "item/completed":
		if n.Item.Type == "userMessage" {
			r.markRead(n.Item.ClientID)
			return
		}
		r.track(method, &n.Item)
		if item := n.Item.execItem(); item != nil {
			r.emit(map[string]any{"type": strings.Replace(method, "/", ".", 1), "item": item})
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
			log.Printf("[CODEX RETRY] %s", openai.FailureForLog(n.Error.text(), r.private))
		}
	case "turn/completed":
		r.completed(n)
	}
}

// track follows what would outlive the turn, see release.
func (r *appRun) track(method string, item *appItem) {
	r.mu.Lock()
	defer r.mu.Unlock()
	switch item.Type {
	case "commandExecution":
		if method == "item/started" {
			r.commands[item.ID] = true
		} else {
			delete(r.commands, item.ID)
		}
	case "collabAgentToolCall":
		r.agents = true
	}
}

func (e *appTurnError) text() string {
	if e.Details != nil && *e.Details != "" && !strings.Contains(e.Message, *e.Details) {
		return e.Message + " (" + *e.Details + ")"
	}
	return e.Message
}

// info is Codex's category of the error; the ones that carry details are
// objects and are left out.
func (e *appTurnError) info() (name string) {
	_ = json.Unmarshal(e.Info, &name)
	return name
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
	r.finished = n.Turn.Status == "completed"
	r.mu.Unlock()
	event := map[string]any{"type": "turn.completed"}
	if usage != nil {
		event["usage"] = usage
	}
	if n.Turn.Status != "completed" && !aborting {
		message := "turn " + n.Turn.Status
		if n.Turn.Error != nil {
			message = n.Turn.Error.text()
			if info := n.Turn.Error.info(); info != "" {
				event["error_info"] = info
			}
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
	r.emitMu.Lock()
	defer r.emitMu.Unlock()
	if !r.closed { // a kept process can still have a word after the turn
		r.lines <- string(line)
	}
}

func (r *appRun) closeLines() {
	r.emitMu.Lock()
	defer r.emitMu.Unlock()
	r.closed = true
	close(r.lines)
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
