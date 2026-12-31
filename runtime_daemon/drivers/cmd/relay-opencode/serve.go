package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// `opencode run` cannot take another message while it works, but the server
// behind it can. `run --standalone` starts a private `opencode serve --stdio`
// and talks to it; a 2.x turn of a session does the same with a server the
// driver has started, so that the driver can hand it messages too.
//
// Verified on opencode 2.4.0:
//   - a prompt with delivery "steer" waits in the session's inbox and joins the
//     running turn at the next step boundary (session.inbox.delivered);
//     `run` goes on until the inbox is empty and prints those steps as well.
//   - an interrupt leaves an undelivered message in the inbox, where the next
//     turn would find it, and `run` does not stop before it is gone.
//   - closing the server's stdin ends it together with the running commands.

// serveStartTimeout bounds each step of starting the server: its address, then
// its event stream. Tests shorten it.
var serveStartTimeout = 30 * time.Second

const (
	serveCloseGrace = 5 * time.Second
	steerTimeout    = 10 * time.Second
	// steeredEvent reports, among the run's own events, that the model has
	// read a steered message.
	steeredEvent = "coreman.steered"
)

var errNoTurn = errors.New("no running turn for this session")

// steeredMessage is one message added to a turn.
type steeredMessage struct {
	id       string // the caller's steer id
	inbox    string // opencode's id; "" until the server has accepted it
	reported bool
}

// server is the private server of one turn.
type server struct {
	cmd      *exec.Cmd
	stdin    io.Closer
	exited   chan struct{}
	url      string
	password string
	dir      string
	key      string // the client session
	uploads  string // where attachments of the session are written

	mu        sync.Mutex
	session   string // the turn's opencode session, known once its prompt is delivered
	delivered map[string]bool
	messages  []*steeredMessage
	ended     bool
	sending   sync.WaitGroup
	endOnce   sync.Once
}

// servers holds the server of the turn running in each session.
var servers = struct {
	sync.Mutex
	m map[string]*server
}{m: map[string]*server{}}

func startServer(key, uploads, workingDir string, env []string) (*server, error) {
	secret := make([]byte, 32)
	if _, err := rand.Read(secret); err != nil {
		return nil, err
	}
	s := &server{key: key, uploads: uploads, dir: workingDir, password: base64.RawURLEncoding.EncodeToString(secret), exited: make(chan struct{}), delivered: map[string]bool{}}
	s.cmd = exec.Command("opencode", "serve", "--stdio", "--port", "0")
	proc.SetNewProcessGroup(s.cmd)
	s.cmd.Env = append(append([]string(nil), env...), "OPENCODE_PASSWORD="+s.password)
	setDir(s.cmd, workingDir)
	stdin, err := s.cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	s.stdin = stdin
	stdout, err := s.cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	stderr := &tailBuffer{limit: stderrTailBytes}
	s.cmd.Stderr = stderr
	// On shutdown `run` stops the turn; the server ends after it.
	if err := proc.StartWith(s.cmd, func() {}); err != nil {
		return nil, fmt.Errorf("failed to start opencode: %v", err)
	}
	ready := make(chan string, 1)
	go func() {
		reader := bufio.NewReader(stdout)
		line, _ := reader.ReadString('\n')
		var started struct {
			URL string `json:"url"`
		}
		_ = json.Unmarshal([]byte(line), &started)
		ready <- started.URL
		io.Copy(io.Discard, reader) //nolint:errcheck // keep the pipe open
		_ = proc.Wait(s.cmd)
		close(s.exited)
	}()
	select {
	case s.url = <-ready:
	case <-time.After(serveStartTimeout):
	}
	if s.url == "" {
		s.close()
		message := "opencode serve did not start"
		if detail := lastErrorLine(stderr.String()); detail != "" {
			message += ": " + detail
		}
		return nil, errors.New(message)
	}
	if err := s.watch(); err != nil {
		s.close()
		return nil, fmt.Errorf("opencode serve events: %v", err)
	}
	if key != "" {
		servers.Lock()
		servers.m[key] = s
		servers.Unlock()
	}
	return s, nil
}

// close ends the server and what it still runs, and waits for it.
func (s *server) close() {
	s.stdin.Close()
	select {
	case <-s.exited:
	case <-time.After(serveCloseGrace):
		proc.KillGroup(s.cmd)
		<-s.exited
	}
}

// local never goes through the node's proxy.
var local = &http.Client{Transport: &http.Transport{}}

func (s *server) request(ctx context.Context, method, path string, body any) (*http.Response, error) {
	var payload io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		payload = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, s.url+path, payload)
	if err != nil {
		return nil, err
	}
	req.SetBasicAuth("opencode", s.password)
	req.Header.Set("x-opencode-directory", url.PathEscape(s.dir))
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := local.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode/100 != 2 {
		defer resp.Body.Close()
		detail, _ := io.ReadAll(io.LimitReader(resp.Body, 500))
		return nil, fmt.Errorf("%s: %s", resp.Status, detail)
	}
	return resp, nil
}

// serverEvent has the fields the driver reads of an /api/event item.
type serverEvent struct {
	Type string `json:"type"`
	Data struct {
		SessionID string `json:"sessionID"`
		InboxID   string `json:"inboxID"`
		Form      struct {
			ID        string `json:"id"`
			SessionID string `json:"sessionID"`
		} `json:"form"`
	} `json:"data"`
}

// watch follows the server's events until it exits. The stream is open when it
// returns.
func (s *server) watch() error {
	ctx, cancel := context.WithCancel(context.Background())
	timer := time.AfterFunc(serveStartTimeout, cancel) // the stream itself has no limit
	resp, err := s.request(ctx, http.MethodGet, "/api/event", nil)
	if !timer.Stop() {
		if err == nil {
			resp.Body.Close()
		}
		return fmt.Errorf("no answer within %s", serveStartTimeout)
	}
	if err != nil {
		cancel()
		return err
	}
	go func() {
		defer cancel()
		defer resp.Body.Close()
		reader := bufio.NewReader(resp.Body)
		for {
			line, err := reader.ReadBytes('\n')
			if err != nil {
				return
			}
			raw, ok := bytes.CutPrefix(line, []byte("data:"))
			if !ok {
				continue
			}
			var ev serverEvent
			if json.Unmarshal(raw, &ev) == nil {
				s.observe(ev)
			}
		}
	}()
	return nil
}

func (s *server) observe(ev serverEvent) {
	switch ev.Type {
	case "session.inbox.delivered":
		s.mu.Lock()
		if s.session == "" {
			s.session = ev.Data.SessionID // subagents come later
		}
		s.delivered[ev.Data.InboxID] = true
		s.mu.Unlock()
	case "form.created":
		// `run` cancels the requests for input of its own sessions. Those of
		// MCP servers belong to no session, and it leaves them to whoever
		// started the server; unanswered, the tool call would never return.
		if form := ev.Data.Form; form.SessionID == "global" {
			go func() {
				ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
				defer cancel()
				if err := s.do(ctx, http.MethodDelete, "/api/session/global/form/"+form.ID, nil, nil); err != nil {
					log.Printf("[OPENCODE] could not cancel a request for input: %v", err)
				}
			}()
		}
	}
}

// do sends one request and decodes its answer into out, unless that is nil.
func (s *server) do(ctx context.Context, method, path string, body, out any) error {
	resp, err := s.request(ctx, method, path, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if out == nil {
		return nil
	}
	return json.NewDecoder(resp.Body).Decode(out)
}

// steer hands one more user message to the turn running in a session. Asking
// again with the same id never adds the message twice.
func steer(sessionID, steerID string, msg openai.ChatMessage) error {
	servers.Lock()
	s := servers.m[sessionID]
	servers.Unlock()
	if s == nil {
		return errNoTurn
	}
	s.mu.Lock()
	if s.ended || s.session == "" {
		s.mu.Unlock()
		return errNoTurn
	}
	for _, m := range s.messages {
		if m.id == steerID {
			s.mu.Unlock()
			return nil
		}
	}
	added := &steeredMessage{id: steerID}
	s.messages = append(s.messages, added)
	session := s.session
	s.sending.Add(1)
	s.mu.Unlock()
	defer s.sending.Done()

	text, paths := lastUserMessage([]openai.ChatMessage{msg}, s.uploads)
	files := make([]map[string]string, 0, len(paths))
	for _, path := range paths {
		files = append(files, map[string]string{"uri": (&url.URL{Scheme: "file", Path: path}).String(), "name": filepath.Base(path)})
	}
	ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
	defer cancel()
	var accepted struct {
		Data struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	err := s.do(ctx, http.MethodPost, "/api/session/"+session+"/prompt", map[string]any{"text": text, "files": files, "delivery": "steer"}, &accepted)
	s.mu.Lock()
	defer s.mu.Unlock()
	if err == nil {
		added.inbox = accepted.Data.ID
	} else if !errors.Is(err, context.DeadlineExceeded) {
		// Without an answer the message may still have arrived: only a
		// refusal lets the same id be sent again.
		for i, m := range s.messages {
			if m == added {
				s.messages = append(s.messages[:i], s.messages[i+1:]...)
				break
			}
		}
	}
	return err
}

// read returns the messages the model reads with the step that `run` has just
// reported as started. One that was delivered but starts no step came too
// late for this turn, or its model call failed: it was not read.
func (s *server) read() (ids []string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, m := range s.messages {
		if !m.reported && s.delivered[m.inbox] {
			m.reported = true
			ids = append(ids, m.id)
		}
	}
	return ids
}

// end closes the turn to steering and takes back what the model has not read,
// which would otherwise open the session's next turn.
func (s *server) end() {
	s.endOnce.Do(func() {
		s.mu.Lock()
		s.ended = true
		s.mu.Unlock()
		servers.Lock()
		if servers.m[s.key] == s {
			delete(servers.m, s.key)
		}
		servers.Unlock()
		s.sending.Wait()
		s.mu.Lock()
		session, unread := s.session, []string{}
		for _, m := range s.messages {
			if m.inbox != "" && !s.delivered[m.inbox] {
				unread = append(unread, m.inbox)
			}
		}
		s.mu.Unlock()
		ctx, cancel := context.WithTimeout(context.Background(), steerTimeout)
		defer cancel()
		for _, inbox := range unread {
			if err := s.do(ctx, http.MethodDelete, "/api/session/"+session+"/inbox/"+inbox, nil, nil); err != nil {
				log.Printf("[OPENCODE] could not take back an unread message: %v", err)
			}
		}
	})
}

// forward writes a run's stdout line to lines, preceded by the messages
// the model reads with it.
func (s *server) forward(line string, lines chan<- string) {
	if strings.HasPrefix(line, `{"type":"step_start"`) {
		for _, id := range s.read() {
			ev, _ := json.Marshal(opencodeEvent{Type: steeredEvent, SteerID: id})
			lines <- string(ev)
		}
	}
	lines <- line
}

func steerHandler(w http.ResponseWriter, r *http.Request) {
	sessionID, steerID, msg, ok := openai.ReadSteer(w, r)
	if !ok {
		return
	}
	if err := steer(sessionID, steerID, msg); errors.Is(err, errNoTurn) {
		openai.WriteError(w, http.StatusNotFound, "no_active_turn", err.Error())
		return
	} else if err != nil {
		openai.WriteError(w, http.StatusConflict, "steer_refused", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Write([]byte(`{"accepted":true}`)) //nolint:errcheck
}
