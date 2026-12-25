package main

import (
	"encoding/json"
	"errors"
	"net/http"
	"sync"

	"clawrelay-api/pkg/openai"
)

// Steering: a message the user adds while their turn runs is one more
// session/prompt on the same conversation. The CLI answers the prompt it was
// working on at once (end_turn) and carries on under the new one, so the turn
// is over when every prompt has been answered; each answer reports only its
// own share of the usage. The CLI never says that the model read a message.
// It does report the usage of each model call when the call ends, and a call
// sees everything sent before it started: see steeredPrompt.
// Verified on agy 1.6.4.

var errNoTurn = errors.New("the session has no running turn")

// steerRequest is a message on its way to the loop of a running turn.
type steerRequest struct {
	id, text string
	result   chan error
}

// steerTarget is a running turn: its loop receives from requests until done
// is closed.
type steerTarget struct {
	requests chan steerRequest
	done     chan struct{}
}

var steerTargets = struct {
	sync.Mutex
	m map[string]*steerTarget
}{m: map[string]*steerTarget{}}

func registerSteer(sessionID string) (target *steerTarget, unregister func()) {
	target = &steerTarget{requests: make(chan steerRequest), done: make(chan struct{})}
	steerTargets.Lock()
	steerTargets.m[sessionID] = target
	steerTargets.Unlock()
	return target, func() {
		steerTargets.Lock()
		if steerTargets.m[sessionID] == target {
			delete(steerTargets.m, sessionID)
		}
		steerTargets.Unlock()
		close(target.done)
	}
}

func steer(sessionID, steerID, text string) error {
	steerTargets.Lock()
	target := steerTargets.m[sessionID]
	steerTargets.Unlock()
	if target == nil {
		return errNoTurn
	}
	req := steerRequest{id: steerID, text: text, result: make(chan error, 1)}
	select {
	case target.requests <- req:
		return <-req.result
	case <-target.done:
		return errNoTurn
	}
}

// steeredPrompt is a message the model has not been seen to read.
type steeredPrompt struct {
	id string
	// tools were running when the message was sent. The next model call starts
	// when they have all ended, and it reads the message.
	tools []string
	// inCall: a model call was running instead. It does not see the message;
	// the one after it does.
	inCall bool
}

// steered tracks the messages added to one turn.
type steered struct {
	known   map[string]bool // by steer id, so that none is sent twice
	pending []*steeredPrompt
	report  func(id string)
}

func (s *steered) add(id string, tools map[string]string) {
	p := &steeredPrompt{id: id}
	for tool, name := range tools {
		if name != "" { // announced and not yet reported as ended
			p.tools = append(p.tools, tool)
		}
	}
	p.inCall = len(p.tools) == 0
	s.known[id] = true
	s.pending = append(s.pending, p)
}

// output is called for everything the model produces, and callEnded at the end
// of a model call.
func (s *steered) output(tools map[string]string, callEnded bool) {
	var left []*steeredPrompt
	for _, p := range s.pending {
		waiting := p.inCall
		for _, tool := range p.tools {
			waiting = waiting || tools[tool] != ""
		}
		if !waiting {
			s.report(p.id)
			continue
		}
		if callEnded {
			p.inCall = false
		}
		left = append(left, p)
	}
	s.pending = left
}

// finished reports the rest: the CLI answers a prompt only after working on it.
func (s *steered) finished() {
	for _, p := range s.pending {
		s.report(p.id)
	}
	s.pending = nil
}

func steerHandler(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		openai.WriteError(w, http.StatusMethodNotAllowed, "method_not_allowed", "Only POST is accepted")
		return
	}
	var body struct {
		SessionID string `json:"session_id"`
		SteerID   string `json:"steer_id"`
		Text      string `json:"text"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.SessionID == "" || body.SteerID == "" || body.Text == "" {
		openai.WriteError(w, http.StatusBadRequest, "invalid_request_error", "session_id, steer_id and text are required")
		return
	}
	if err := steer(body.SessionID, body.SteerID, body.Text); err != nil {
		openai.WriteError(w, http.StatusNotFound, "no_active_turn", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Write([]byte(`{"accepted":true}`)) //nolint:errcheck
}
