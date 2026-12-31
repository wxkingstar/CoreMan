package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
)

// OpenCode 2.x exposes a private server for each turn. When a resumed session's
// latest observed context use has reached the request's max_context_tokens, the
// server compacts the session before the user's prompt runs, so the turn does
// not start inside a full context window. Compaction failures never fail the
// turn: they are logged and cooled down for compactRetryAfter. OpenCode 1.x has
// no such server API and is left untouched.

const (
	compactTimeout      = 15 * time.Minute
	compactRetryAfter   = 30 * time.Minute
	compactRequestGrace = 30 * time.Second
	compactingNotice    = "⏳ 对话内容较长，正在压缩上下文，请稍等…\n\n"
)

// compactPollInterval and compactKeepalive are package vars so tests can
// shorten them.
var (
	compactPollInterval = 500 * time.Millisecond
	compactKeepalive    = 30 * time.Second
)

// sessionContextTokens holds each opencode session's latest context use:
// input + cache.read of its most recent step.
var sessionContextTokens = struct {
	sync.Mutex
	m map[string]int
}{m: map[string]int{}}

func setSessionContextTokens(sessionID string, used int) {
	if sessionID == "" || used < 0 {
		return
	}
	sessionContextTokens.Lock()
	sessionContextTokens.m[sessionID] = used
	sessionContextTokens.Unlock()
}

func sessionContextUsed(sessionID string) int {
	if sessionID == "" {
		return 0
	}
	sessionContextTokens.Lock()
	defer sessionContextTokens.Unlock()
	return sessionContextTokens.m[sessionID]
}

func resetSessionContextTokens(sessionID string, tokens int) {
	if sessionID == "" {
		return
	}
	if tokens < 0 {
		tokens = 0
	}
	sessionContextTokens.Lock()
	sessionContextTokens.m[sessionID] = tokens
	sessionContextTokens.Unlock()
}

// noteStepContextTokens records the context size a step read.
func noteStepContextTokens(sessionID string, part *opencodePart) {
	if sessionID == "" || part == nil || part.Tokens == nil {
		return
	}
	if used := part.Tokens.Input + part.Tokens.Cache.Read; used > 0 {
		setSessionContextTokens(sessionID, used)
	}
}

func maxContextTokensOf(req *openai.ChatCompletionRequest) int {
	if req != nil && req.MaxContextTokens != nil && *req.MaxContextTokens > 0 {
		return *req.MaxContextTokens
	}
	return 0
}

type compactJob struct{ done chan struct{} }

var (
	compactMu    sync.Mutex
	compactJobs  = map[string]*compactJob{}
	compactFails = map[string]time.Time{}
	// runCompaction starts a private server and compacts sessionID in a
	// detached background context. Swapped out in tests.
	runCompaction = compactDetachedServer
)

func compactDetachedServer(ctx context.Context, sessionID, uploads, workingDir string, env []string) error {
	srv, err := startServer("", uploads, workingDir, env)
	if err != nil {
		return err
	}
	defer srv.close()
	return compactViaServer(ctx, srv, sessionID, nil, nil)
}

// compactionDue reports whether sessionID has reached maxContextTokens and is
// not within the retry cooldown of a failed compaction.
func compactionDue(sessionID string, maxContextTokens int) bool {
	if sessionID == "" || maxContextTokens <= 0 {
		return false
	}
	if sessionContextUsed(sessionID) < maxContextTokens {
		return false
	}
	compactMu.Lock()
	defer compactMu.Unlock()
	return time.Since(compactFails[sessionID]) >= compactRetryAfter
}

// ensureCompaction returns the compaction running on input.Session, first
// starting one in a detached background context when the session's latest
// context use has reached maxContextTokens. A client disconnect or superseding
// message stops waiting without aborting the compaction; the next turn joins
// the same job.
func ensureCompaction(input opencodeInput, workingDir string, env []string) *compactJob {
	if !v2() || !input.IsResume || input.Session == "" || input.Gone || slices.Contains(input.Args, "--fork") {
		return nil
	}
	compactMu.Lock()
	if job := compactJobs[input.Session]; job != nil {
		compactMu.Unlock()
		return job
	}
	if input.MaxContextTokens <= 0 || time.Since(compactFails[input.Session]) < compactRetryAfter {
		compactMu.Unlock()
		return nil
	}
	used := sessionContextUsed(input.Session)
	if used < input.MaxContextTokens {
		compactMu.Unlock()
		return nil
	}
	job := &compactJob{done: make(chan struct{})}
	compactJobs[input.Session] = job
	compactMu.Unlock()

	session := input.Session
	uploads := input.Uploads
	envCopy := append([]string(nil), env...)
	log.Printf("[OPENCODE COMPACT] session=%s context %d/%d, compacting", session, used, input.MaxContextTokens)
	go func() {
		started := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), compactTimeout)
		err := runCompaction(ctx, session, uploads, workingDir, envCopy)
		cancel()
		compactMu.Lock()
		delete(compactJobs, session)
		if err != nil {
			compactFails[session] = time.Now()
			log.Printf("[OPENCODE COMPACT] session=%s failed after %s: %v", session, time.Since(started).Round(time.Second), err)
		} else {
			delete(compactFails, session)
			// A completed compaction reports the tokens fed INTO the summarizer (the
			// pre-compaction context), not what remains. Clearing the observation lets
			// the next real turn's step_finish record the actual post-compaction size.
			resetSessionContextTokens(session, 0)
			log.Printf("[OPENCODE COMPACT] session=%s done in %s", session, time.Since(started).Round(time.Second))
		}
		compactMu.Unlock()
		close(job.done)
	}()
	return job
}

// awaitCompaction blocks until job finishes, calling keepalive every
// compactKeepalive. false means the caller's context ended first; the detached
// compaction keeps running in the background for the next turn.
func awaitCompaction(ctx context.Context, job *compactJob, keepalive func()) bool {
	tick := time.NewTicker(compactKeepalive)
	defer tick.Stop()
	for {
		select {
		case <-job.done:
			return true
		case <-ctx.Done():
			return false
		case <-tick.C:
			if keepalive != nil {
				keepalive()
			}
		}
	}
}

// maybeCompactSession compacts a resumed 2.x session on the turn's private
// server before the user's prompt runs. A compaction failure is recorded and
// leaves the turn to proceed; only a cancelled turn aborts (context error).
func maybeCompactSession(ctx context.Context, srv *server, input opencodeInput, notice, keepalive func()) error {
	if !v2() || !input.IsResume || input.Session == "" || input.Gone || slices.Contains(input.Args, "--fork") {
		return nil
	}
	if !compactionDue(input.Session, input.MaxContextTokens) {
		return nil
	}
	used := sessionContextUsed(input.Session)
	log.Printf("[OPENCODE COMPACT] session=%s context %d/%d, compacting", input.Session, used, input.MaxContextTokens)
	if err := compactViaServer(ctx, srv, input.Session, notice, keepalive); err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		compactMu.Lock()
		compactFails[input.Session] = time.Now()
		compactMu.Unlock()
		log.Printf("[OPENCODE COMPACT] session=%s failed: %v", input.Session, err)
		return nil
	}
	compactMu.Lock()
	delete(compactFails, input.Session)
	compactMu.Unlock()
	// A completed compaction reports the tokens fed INTO the summarizer (the
	// pre-compaction context), not what remains. Clearing the observation lets
	// the next real turn's step_finish record the actual post-compaction size;
	// storing the reported figure would leave it >= the limit and compact on
	// every following turn.
	resetSessionContextTokens(input.Session, 0)
	log.Printf("[OPENCODE COMPACT] session=%s done", input.Session)
	return nil
}

// compactViaServer asks the private server to compact sessionID and waits for
// that compaction to complete. The context already holds older compaction
// messages of the same session, so only the entry created by this run (by the
// id the POST returned, or beyond the pre-POST snapshot when no id is
// available) counts. Keepalive keeps ticking while a request or poll is in
// flight.
func compactViaServer(ctx context.Context, srv *server, sessionID string, notice, keepalive func()) error {
	if notice != nil {
		notice()
	}
	ctx, cancel := context.WithTimeout(ctx, compactTimeout)
	defer cancel()
	keep := time.NewTicker(compactKeepalive)
	defer keep.Stop()

	// Snapshot existing compaction messages before starting a new compaction.
	preRaw, err := fetchSessionContext(ctx, srv, sessionID)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("context before compaction: %w", err)
	}
	preEntries := collectCompactionMessages(preRaw)
	preIDs := map[string]bool{}
	for _, e := range preEntries {
		for _, id := range e.IDs {
			preIDs[id] = true
		}
	}
	preCount := len(preEntries)

	postDone := make(chan struct {
		id  string
		err error
	}, 1)
	go func() {
		id, err := requestCompaction(ctx, srv, sessionID)
		postDone <- struct {
			id  string
			err error
		}{id: id, err: err}
	}()
	var postID string
	for posted := false; !posted; {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-keep.C:
			if keepalive != nil {
				keepalive()
			}
		case r := <-postDone:
			if r.err != nil {
				return fmt.Errorf("compact request: %w", r.err)
			}
			postID = r.id
			posted = true
		}
	}

	pollTimer := time.NewTicker(compactPollInterval)
	defer pollTimer.Stop()
	type pollResult struct {
		raw []byte
		err error
	}
	results := make(chan pollResult, 1)
	startPoll := func() {
		go func() {
			raw, err := fetchSessionContext(ctx, srv, sessionID)
			results <- pollResult{raw: raw, err: err}
		}()
	}
	startPoll()
	inFlight := true
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-keep.C:
			if keepalive != nil {
				keepalive()
			}
		case r := <-results:
			inFlight = false
			if r.err != nil {
				if ctx.Err() != nil {
					return ctx.Err()
				}
				return r.err
			}
			entries := collectCompactionMessages(r.raw)
			entry, ok := compactionForRun(entries, postID, preIDs, preCount)
			if !ok {
				continue
			}
			switch entry.Status {
			case "completed", "complete", "success", "succeeded", "done":
				return nil
			case "failed", "error", "cancelled", "canceled":
				return fmt.Errorf("compaction %s", entry.Status)
			}
		case <-pollTimer.C:
			if !inFlight {
				inFlight = true
				startPoll()
			}
		}
	}
}

// requestCompaction issues POST /compact and returns the new compaction
// message id when the response carries one.
func requestCompaction(ctx context.Context, srv *server, sessionID string) (string, error) {
	reqCtx, cancel := context.WithTimeout(ctx, compactRequestGrace)
	defer cancel()
	resp, err := srv.request(reqCtx, http.MethodPost, "/api/session/"+url.PathEscape(sessionID)+"/compact", map[string]any{})
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", err
	}
	return parseCompactResponseID(raw), nil
}

// parseCompactResponseID reads the compaction message id from a POST /compact
// response ({"data":{"id":"<msg_id>"}}).
func parseCompactResponseID(raw []byte) string {
	var v struct {
		ID   string `json:"id"`
		Data struct {
			ID      string `json:"id"`
			Message struct {
				ID string `json:"id"`
			} `json:"message"`
		} `json:"data"`
	}
	if json.Unmarshal(raw, &v) != nil {
		return ""
	}
	for _, id := range []string{v.Data.ID, v.Data.Message.ID, v.ID} {
		if id = strings.TrimSpace(id); id != "" {
			return id
		}
	}
	return ""
}

// compactionForRun selects the compaction message belonging to this run.
// If an entry carries the POST-returned id, it wins immediately; otherwise an
// entry must have an id absent from the pre-POST snapshot (OpenCode 2.x may
// assign the compaction message a different id than the inbox item) or appear
// beyond the pre-POST compaction count.
func compactionForRun(entries []compactionMessage, postID string, preIDs map[string]bool, preCount int) (compactionMessage, bool) {
	if postID != "" {
		for _, e := range entries {
			if slices.Contains(e.IDs, postID) {
				return e, true
			}
		}
	}
	for i := len(entries) - 1; i >= 0; i-- {
		e := entries[i]
		if len(e.IDs) > 0 {
			hasKnown, hasUnknown := false, false
			for _, id := range e.IDs {
				if preIDs[id] {
					hasKnown = true
				} else {
					hasUnknown = true
				}
			}
			if hasUnknown && !hasKnown {
				return e, true
			}
			continue
		}
		if i >= preCount {
			return e, true
		}
	}
	return compactionMessage{}, false
}

func fetchSessionContext(ctx context.Context, srv *server, sessionID string) ([]byte, error) {
	reqCtx, cancel := context.WithTimeout(ctx, compactRequestGrace)
	defer cancel()
	resp, err := srv.request(reqCtx, http.MethodGet, "/api/session/"+url.PathEscape(sessionID)+"/context", nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	return io.ReadAll(io.LimitReader(resp.Body, 8<<20))
}

// compactionMessage is one compaction entry found in a /context response.
type compactionMessage struct {
	IDs    []string
	Status string
	Tokens int
}

// parseCompactionContext returns the latest compaction status and token count
// in a /context response.
func parseCompactionContext(raw []byte) (status string, tokens int) {
	entries := collectCompactionMessages(raw)
	if len(entries) == 0 {
		return "", 0
	}
	last := entries[len(entries)-1]
	return last.Status, last.Tokens
}

// collectCompactionMessages walks a /context response deterministically:
// arrays in index order and object fields in sorted key order. Shapes across
// opencode builds differ, so a compaction entry is a message/part whose type,
// role, kind or name is "compaction", or an object carrying a "compaction"
// summary. Ids seen on enclosing messages are inherited by their parts.
func collectCompactionMessages(raw []byte) []compactionMessage {
	var root any
	if json.Unmarshal(raw, &root) != nil {
		return nil
	}
	var out []compactionMessage
	var visit func(any, []string)
	visit = func(node any, inherited []string) {
		switch x := node.(type) {
		case []any:
			for _, child := range x {
				visit(child, inherited)
			}
		case map[string]any:
			ids := append([]string(nil), inherited...)
			addID := func(id string) {
				id = strings.TrimSpace(id)
				if id != "" && !slices.Contains(ids, id) {
					ids = append(ids, id)
				}
			}
			addID(nodeID(x))
			if isDirectCompaction(x) {
				status := compactionStatus(x)
				tokens := compactionTokens(x)
				if c, ok := x["compaction"].(map[string]any); ok {
					addID(nodeID(c))
					if status == "" {
						status = compactionStatus(c)
					}
					if tokens == 0 {
						tokens = compactionTokens(c)
					}
				}
				out = append(out, compactionMessage{IDs: ids, Status: status, Tokens: tokens})
				return
			}
			if c, ok := x["compaction"].(map[string]any); ok {
				cids := append([]string(nil), ids...)
				if id := nodeID(c); id != "" && !slices.Contains(cids, id) {
					cids = append(cids, id)
				}
				status := compactionStatus(c)
				if status == "" {
					status = compactionStatus(x)
				}
				tokens := compactionTokens(c)
				if tokens == 0 {
					tokens = compactionTokens(x)
				}
				out = append(out, compactionMessage{IDs: cids, Status: status, Tokens: tokens})
			}
			keys := make([]string, 0, len(x))
			for k := range x {
				if k != "compaction" {
					keys = append(keys, k)
				}
			}
			sort.Strings(keys)
			for _, k := range keys {
				visit(x[k], ids)
			}
		}
	}
	visit(root, nil)
	return out
}

// nodeID reads the id of a message/part/compaction object, including an id on
// its nested info/message/part envelope.
func nodeID(m map[string]any) string {
	for _, key := range []string{"id", "messageID", "message_id", "compactionID", "compaction_id"} {
		if s, ok := m[key].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	for _, key := range []string{"info", "message", "part"} {
		if child, ok := m[key].(map[string]any); ok {
			if s := nodeID(child); s != "" {
				return s
			}
		}
	}
	return ""
}

func isDirectCompaction(m map[string]any) bool {
	for _, key := range []string{"type", "role", "kind", "name"} {
		if s, ok := m[key].(string); ok && strings.EqualFold(strings.TrimSpace(s), "compaction") {
			return true
		}
	}
	return false
}

func compactionStatus(m map[string]any) string {
	if s, ok := m["status"].(string); ok {
		return strings.ToLower(strings.TrimSpace(s))
	}
	if state, ok := m["state"].(map[string]any); ok {
		if s, ok := state["status"].(string); ok {
			return strings.ToLower(strings.TrimSpace(s))
		}
	}
	return ""
}

func compactionTokens(m map[string]any) int {
	if n, ok := numberFrom(m, "post_tokens", "tokens", "token_count", "context_tokens", "used_tokens", "total_tokens"); ok {
		return n
	}
	// Token usage object shape: input + cache.read (the same measure tracked
	// from step_finish events).
	if tok, ok := m["tokens"].(map[string]any); ok {
		if n, ok := inputPlusCacheRead(tok); ok {
			return n
		}
	}
	if usage, ok := m["usage"].(map[string]any); ok {
		if n, ok := inputPlusCacheRead(usage); ok {
			return n
		}
	}
	return 0
}

func numberFrom(m map[string]any, keys ...string) (int, bool) {
	for _, key := range keys {
		switch v := m[key].(type) {
		case float64:
			if v >= 0 {
				return int(v), true
			}
		}
	}
	return 0, false
}

func inputPlusCacheRead(tok map[string]any) (int, bool) {
	in, ok1 := numberFrom(tok, "input", "input_tokens", "inputTokens")
	if !ok1 {
		return 0, false
	}
	cacheRead := 0
	if cache, ok := tok["cache"].(map[string]any); ok {
		if n, ok := numberFrom(cache, "read", "read_tokens"); ok {
			cacheRead = n
		}
	} else if n, ok := numberFrom(tok, "cache_read", "cache_read_tokens", "cacheRead", "cacheReadInputTokens"); ok {
		cacheRead = n
	}
	return in + cacheRead, true
}
