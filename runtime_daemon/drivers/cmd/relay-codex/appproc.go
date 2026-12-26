package main

import (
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

	"clawrelay-api/pkg/proc"
)

// appCloseGrace is how long app-server may take to exit after its stdin closed;
// it stops the turn's commands on the way out.
const appCloseGrace = 5 * time.Second

// How long app-server may take to answer the steps that start a turn: without
// a limit a silent one holds the turn, and its session, to the platform's own.
// thread/start and thread/resume also read the history and start MCP servers.
// Tests shorten them.
var (
	initTimeout  = 60 * time.Second
	startTimeout = 3 * time.Minute
)

var errAppClosed = errors.New("codex app-server exited")

type appMessage struct {
	ID     json.RawMessage `json:"id,omitempty"`
	Method string          `json:"method,omitempty"`
	Params json.RawMessage `json:"params,omitempty"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  json.RawMessage `json:"error,omitempty"`
}

// appProc is one `codex app-server` child. It serves one turn at a time and may
// be kept for the session's next one (warm.go). Nothing that belongs to a turn
// or a person is in its environment or on its command line: that all goes with
// the thread (threadConfig), so that the next turn can replace it.
type appProc struct {
	cmd        *exec.Cmd
	stdin      io.WriteCloser
	stderr     *tailBuffer
	workingDir string
	stamp      string // what the process read once, at its start (processStamp)
	turns      int    // finished turns; only the turn in charge touches it

	writeMu sync.Mutex

	mu       sync.Mutex
	nextID   int
	pending  map[string]chan appMessage
	run      *appRun           // the turn being served; nil while kept
	vars     map[string]string // that turn's variables, to redact stderr
	unloaded bool              // the thread was dropped from memory since settle
	foreign  bool              // another thread, a subagent's, has worked here
	stopping bool              // the driver is shutting down

	exited  chan struct{} // closed when stdout ended
	reaped  chan struct{} // closed when the child was waited for
	waitErr error         // written once, before close(reaped)
	readErr error         // why reading stdout was given up; before close(exited)
}

// startAppProc starts and initializes a child for run.
func startAppProc(run *appRun, workingDir, tempDir string, vars map[string]string) (*appProc, error) {
	cmd := exec.Command("codex", "app-server")
	proc.SetNewProcessGroup(cmd)
	cmd.Env = cleanEnv(nil)
	if tempDir != "" {
		cmd.Env = append(cmd.Env, "TMPDIR="+tempDir)
	}
	if workingDir != "" {
		cmd.Dir = workingDir
	}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, fmt.Errorf("failed to create stdin pipe: %v", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, fmt.Errorf("failed to create stdout pipe: %v", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, fmt.Errorf("failed to create stderr pipe: %v", err)
	}
	p := &appProc{
		cmd: cmd, stdin: stdin, workingDir: workingDir, stamp: processStamp(workingDir),
		pending: map[string]chan appMessage{}, run: run, vars: vars,
		exited: make(chan struct{}), reaped: make(chan struct{}),
	}
	// SIGINT would end app-server at once and leave its command running.
	if err := proc.StartWith(cmd, p.interrupt); err != nil {
		return nil, fmt.Errorf("failed to start codex: %v", err)
	}
	stderr, stderrDone := tailStderr(stderrPipe, func() map[string]string {
		p.mu.Lock()
		defer p.mu.Unlock()
		return p.vars
	})
	p.stderr = stderr
	go p.read(stdout)
	go func() {
		<-p.exited
		stderrDone.Wait()
		p.waitErr = proc.Wait(cmd)
		if p.readErr != nil {
			p.waitErr = fmt.Errorf("codex was stopped: %w", p.readErr)
		}
		if p.waitErr != nil {
			log.Printf("codex command error: %v", p.waitErr)
		}
		close(p.reaped)
	}()
	return p, nil
}

func (p *appProc) initialize() error {
	if _, err := p.callWithin(initTimeout, "initialize", map[string]any{
		"clientInfo":   map[string]string{"name": "coreman-relay-codex", "version": version},
		"capabilities": map[string]bool{"experimentalApi": true},
	}); err != nil {
		return err
	}
	return p.write(appMessage{Method: "initialized"})
}

// serve puts a kept child on a new turn.
func (p *appProc) serve(run *appRun, vars map[string]string) {
	p.stderr.reset()
	p.mu.Lock()
	p.run, p.vars = run, vars
	p.mu.Unlock()
}

// interrupt is how the driver's shutdown stops the child: a running turn is
// interrupted and then closes it, a kept child closes now.
func (p *appProc) interrupt() {
	p.mu.Lock()
	p.stopping = true
	run := p.run
	p.mu.Unlock()
	if run != nil {
		run.interrupt()
		return
	}
	go p.closeStdin()
}

func (p *appProc) closeStdin() {
	p.writeMu.Lock()
	defer p.writeMu.Unlock()
	_ = p.stdin.Close()
}

// close ends the child and returns once it was reaped. app-server gets its
// stdin closed first: killed outright it leaves the command it was running
// behind.
func (p *appProc) close() {
	p.closeStdin()
	select {
	case <-p.exited:
	case <-time.After(appCloseGrace):
		log.Printf("codex app-server still running %s after its stdin closed, killing it", appCloseGrace)
		proc.KillGroup(p.cmd)
	}
	<-p.reaped
}

func (p *appProc) write(msg appMessage) error {
	line, err := json.Marshal(msg)
	if err != nil {
		return err
	}
	p.writeMu.Lock()
	defer p.writeMu.Unlock()
	if _, err := p.stdin.Write(append(line, '\n')); err != nil {
		return errAppClosed
	}
	return nil
}

// callWithin is call for a step that must be answered in time.
func (p *appProc) callWithin(limit time.Duration, method string, params any) (json.RawMessage, error) {
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	raw, err := p.call(ctx, method, params)
	if errors.Is(err, context.DeadlineExceeded) {
		err = fmt.Errorf("codex did not answer %s within %s", method, limit)
	}
	return raw, err
}

func (p *appProc) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	raw, err := json.Marshal(params)
	if err != nil {
		return nil, err
	}
	reply := make(chan appMessage, 1)
	p.mu.Lock()
	p.nextID++
	id := fmt.Sprint(p.nextID)
	p.pending[id] = reply
	p.mu.Unlock()
	defer func() {
		p.mu.Lock()
		delete(p.pending, id)
		p.mu.Unlock()
	}()
	if err := p.write(appMessage{ID: json.RawMessage(id), Method: method, Params: raw}); err != nil {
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
	case <-p.exited:
		return nil, errAppClosed
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// read dispatches everything app-server says until its stdout ends.
func (p *appProc) read(stdout io.Reader) {
	defer close(p.exited)
	p.readErr = proc.ReadLines(stdout, p.closeStdin, func() { proc.KillGroup(p.cmd) }, func(line []byte) {
		var msg appMessage
		if json.Unmarshal(line, &msg) != nil {
			return
		}
		switch {
		case msg.Method == "":
			p.mu.Lock()
			reply := p.pending[string(msg.ID)]
			delete(p.pending, string(msg.ID))
			p.mu.Unlock()
			if reply != nil {
				reply <- msg
			}
		case len(msg.ID) > 0:
			p.refuse(msg)
		default:
			p.notify(msg)
		}
	})
}

// refuse answers a request app-server makes of its client. Nobody is there to
// approve or fill in anything, and an unanswered request would hold the turn.
func (p *appProc) refuse(msg appMessage) {
	reply := appMessage{ID: msg.ID}
	if msg.Method == "mcpServer/elicitation/request" {
		reply.Result = json.RawMessage(`{"action":"cancel"}`)
	} else {
		reply.Error = json.RawMessage(`{"code":-32601,"message":"not supported by this client"}`)
	}
	if err := p.write(reply); err != nil {
		log.Printf("codex request %s could not be answered: %v", msg.Method, err)
	}
}

type appNotice struct {
	ThreadID string  `json:"threadId"`
	Item     appItem `json:"item"`
	Status   struct {
		Type string `json:"type"`
	} `json:"status"`
	Turn struct {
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

// notify passes the turn's own notifications on to it.
func (p *appProc) notify(msg appMessage) {
	switch msg.Method {
	case "item/started", "item/completed", "turn/plan/updated", "thread/tokenUsage/updated", "error", "turn/completed", "thread/status/changed":
	default:
		return // deltas, status changes, account updates
	}
	var n appNotice
	if err := json.Unmarshal(msg.Params, &n); err != nil {
		if msg.Method != "thread/status/changed" {
			log.Printf("[CODEX PARSE ERR] %s: %v", msg.Method, err)
		}
		return
	}
	if msg.Method == "thread/status/changed" {
		if n.Status.Type == "notLoaded" {
			p.mu.Lock()
			p.unloaded = true
			p.mu.Unlock()
		}
		return
	}
	p.mu.Lock()
	run := p.run
	p.mu.Unlock()
	if run != nil && run.owns(n.ThreadID) {
		run.notify(msg.Method, n)
		return
	}
	// A subagent's own thread, or something still going on after the turn.
	if strings.HasPrefix(msg.Method, "item/") || strings.HasPrefix(msg.Method, "turn/") {
		p.mu.Lock()
		p.foreign = true
		p.mu.Unlock()
	}
}
