package main

import (
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"sync"

	"clawrelay-api/pkg/openai"
)

// Steering: a message the user adds while their turn runs goes into the same
// process. The CLI (2.1.358, --replay-user-messages) takes it in after the
// tool call at hand and echoes it with our uuid: that echo is the proof that
// the model reads it, reported as an x_runtime.steered frame. A message that
// arrives while the last text is being written is not taken into that turn:
// the CLI ends it with a result and goes on with one more turn of its own. So
// a result only ends the request once every message sent has been echoed.

var errNoTurn = errors.New("the session has no running turn")

// steerTurns maps a session to the per-request process answering it. A turn
// answered in the background phase is found in liveSessions instead.
var steerTurns = struct {
	sync.Mutex
	m map[string]*procHandle
}{m: map[string]*procHandle{}}

func registerSteer(sessionID string, h *procHandle) (unregister func()) {
	steerTurns.Lock()
	steerTurns.m[sessionID] = h
	steerTurns.Unlock()
	return func() {
		steerTurns.Lock()
		if steerTurns.m[sessionID] == h {
			delete(steerTurns.m, sessionID)
		}
		steerTurns.Unlock()
	}
}

func steer(sessionID, steerID, text string) error {
	steerTurns.Lock()
	h := steerTurns.m[sessionID]
	steerTurns.Unlock()
	var p *claudeProc
	if h != nil {
		p = h.current()
	} else if s := lookupLive(sessionID); s != nil {
		p = s.p
	}
	if p == nil {
		return errNoTurn
	}
	return p.steer(steerID, text)
}

// sentMessage is a message written to a running process.
type sentMessage struct {
	uuid    string
	steerID string // "" for the message of a chat that joined the process
	read    bool
}

// steer writes one more message for the running turn. The same id is written
// once.
func (p *claudeProc) steer(steerID, text string) error {
	p.mu.Lock()
	for _, m := range p.sent {
		if m.steerID == steerID {
			p.mu.Unlock()
			return nil
		}
	}
	if !p.turnOpen || p.stdinClosed || p.closing {
		p.mu.Unlock()
		return errNoTurn
	}
	m := p.addSentLocked(steerID)
	p.mu.Unlock()
	// Listed before it is written: a result observed meanwhile waits for it.
	if err := p.writeLine([]byte(userMessageLine([]promptBlock{{Type: "text", Text: text}}, m.uuid))); err != nil {
		return errNoTurn
	}
	return nil
}

// beginTurn opens a turn for a chat that joins the process and returns the
// uuid its message must carry: results before its echo belong to the turn
// that was running already.
func (p *claudeProc) beginTurn() string {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.turnOpen = true
	return p.addSentLocked("").uuid
}

func (p *claudeProc) addSentLocked(steerID string) *sentMessage {
	m := &sentMessage{uuid: newUUID(), steerID: steerID}
	p.sent = append(p.sent, m)
	return m
}

func (p *claudeProc) markReadLocked(uuid string) {
	for _, m := range p.sent {
		if m.uuid == uuid {
			m.read = true
		}
	}
}

func (p *claudeProc) unreadLocked() []*sentMessage {
	var out []*sentMessage
	for _, m := range p.sent {
		if !m.read {
			out = append(out, m)
		}
	}
	return out
}

// steerIDOf returns the steer id of an echoed message, "" for any other.
func (p *claudeProc) steerIDOf(uuid string) string {
	if p == nil {
		return ""
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	for _, m := range p.sent {
		if m.uuid == uuid {
			return m.steerID
		}
	}
	return ""
}

// withdraw takes back the messages the model has not read. Without it the CLI
// would answer them in a turn of their own after an interrupt.
func (p *claudeProc) withdraw() {
	p.mu.Lock()
	unread := p.unreadLocked()
	p.mu.Unlock()
	for _, m := range unread {
		if err := p.control(map[string]any{"subtype": "cancel_async_message", "message_uuid": m.uuid}); err != nil {
			log.Printf("[steer] withdrawing an unread message: %v", err)
			return
		}
	}
}

func newUUID() string {
	var u [16]byte
	rand.Read(u[:]) //nolint:errcheck // never fails
	u[6] = u[6]&0x0f | 0x40
	u[8] = u[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", u[0:4], u[4:6], u[6:8], u[8:10], u[10:])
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
