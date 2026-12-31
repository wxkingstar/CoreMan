package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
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
	// maxConsecutivePollErrors tolerates transient /context failures (e.g. a
	// 5xx or timeout) before giving up on compaction.
	maxConsecutivePollErrors = 5
	// maxContextBytes bounds the /context response read; larger responses are
	// reported as an error instead of being silently truncated.
	maxContextBytes = 64 << 20
)

// compactPollInterval and compactKeepalive are package vars so tests can
// shorten them.
var (
	compactPollInterval = 500 * time.Millisecond
	compactKeepalive    = 30 * time.Second

	// In-memory context token / failure maps are bounded so they never grow
	// without limit across long-running drivers. Vars so tests can shorten.
	sessionContextTTL        = 7 * 24 * time.Hour
	sessionContextMaxEntries = 2048
	compactFailTTL           = 7 * 24 * time.Hour
	compactFailMaxEntries    = 2048
)

var (
	errContextResponseTooLarge = fmt.Errorf("context response exceeds %d MiB limit", maxContextBytes>>20)
	errInvalidContextResponse  = errors.New("invalid context response")
)

// sessionContextEntry is one opencode session's latest observed context use.
type sessionContextEntry struct {
	tokens int
	at     time.Time
}

// sessionContextTokens holds each opencode session's latest context use:
// input + cache.read + cache.write of its most recent step.
var sessionContextTokens = struct {
	sync.Mutex
	m map[string]sessionContextEntry
}{m: map[string]sessionContextEntry{}}

func pruneSessionContextLocked(now time.Time) {
	for id, e := range sessionContextTokens.m {
		if now.Sub(e.at) > sessionContextTTL {
			delete(sessionContextTokens.m, id)
		}
	}
	over := len(sessionContextTokens.m) - sessionContextMaxEntries
	if over <= 0 {
		return
	}
	oldest := make([]struct {
		id string
		at time.Time
	}, 0, len(sessionContextTokens.m))
	for id, e := range sessionContextTokens.m {
		oldest = append(oldest, struct {
			id string
			at time.Time
		}{id, e.at})
	}
	sort.Slice(oldest, func(i, j int) bool { return oldest[i].at.Before(oldest[j].at) })
	for i := 0; i < over; i++ {
		delete(sessionContextTokens.m, oldest[i].id)
	}
}

type persistedContextTokens struct {
	Session string `json:"session"`
	Tokens  int    `json:"tokens"`
}

func validSessionPathID(id string) bool {
	return id != "" && id != "." && id != ".." && filepath.Base(id) == id && !strings.ContainsAny(id, `/\`)
}

func contextTokensPath(clientSessionID string) string {
	if sessionStore == nil || !validSessionPathID(clientSessionID) {
		return ""
	}
	return filepath.Join(sessionStore.AbsDir(), clientSessionID, "context_tokens.json")
}

// persistContextTokens writes the observed context use into the client
// session's directory so it survives driver restarts and sandboxed assistants.
// Safe no-op without a session store or client session id.
func persistContextTokens(clientSessionID, sessionID string, tokens int) {
	path := contextTokensPath(clientSessionID)
	if path == "" || sessionID == "" {
		return
	}
	data, err := json.Marshal(persistedContextTokens{Session: sessionID, Tokens: tokens})
	if err != nil {
		return
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0755); err != nil {
		log.Printf("[OPENCODE COMPACT] could not persist context tokens: %v", err)
		return
	}
	tmp, err := os.CreateTemp(dir, ".context-tokens-*")
	if err != nil {
		log.Printf("[OPENCODE COMPACT] could not persist context tokens: %v", err)
		return
	}
	defer os.Remove(tmp.Name())
	if _, err = tmp.Write(data); err == nil {
		err = tmp.Close()
	} else {
		tmp.Close()
	}
	if err == nil {
		err = os.Rename(tmp.Name(), path)
	}
	if err != nil {
		log.Printf("[OPENCODE COMPACT] could not persist context tokens: %v", err)
	}
}

// loadPersistedContextTokens reads a client session's saved context use; the
// opencode session must match so a rebound session never inherits a stale count.
func loadPersistedContextTokens(clientSessionID, sessionID string) (int, bool) {
	path := contextTokensPath(clientSessionID)
	if path == "" || sessionID == "" {
		return 0, false
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	var rec persistedContextTokens
	if json.Unmarshal(raw, &rec) != nil || rec.Session != sessionID || rec.Tokens < 0 {
		return 0, false
	}
	return rec.Tokens, true
}

func setSessionContextTokens(sessionID string, used int) {
	setSessionContextTokensFor(sessionID, "", used)
}

func setSessionContextTokensFor(sessionID, clientSessionID string, used int) {
	if sessionID == "" || used < 0 {
		return
	}
	now := time.Now()
	sessionContextTokens.Lock()
	pruneSessionContextLocked(now)
	sessionContextTokens.m[sessionID] = sessionContextEntry{tokens: used, at: now}
	persistContextTokens(clientSessionID, sessionID, used)
	sessionContextTokens.Unlock()
}

func sessionContextUsed(sessionID, clientSessionID string) int {
	if sessionID == "" {
		return 0
	}
	now := time.Now()
	sessionContextTokens.Lock()
	defer sessionContextTokens.Unlock()
	pruneSessionContextLocked(now)
	if e, ok := sessionContextTokens.m[sessionID]; ok {
		return e.tokens
	}
	if clientSessionID == "" {
		return 0
	}
	used, ok := loadPersistedContextTokens(clientSessionID, sessionID)
	if !ok {
		return 0
	}
	sessionContextTokens.m[sessionID] = sessionContextEntry{tokens: used, at: now}
	return used
}

func resetSessionContextTokens(sessionID string, tokens int) {
	resetSessionContextTokensFor(sessionID, "", tokens)
}

func resetSessionContextTokensFor(sessionID, clientSessionID string, tokens int) {
	if sessionID == "" {
		return
	}
	if tokens < 0 {
		tokens = 0
	}
	now := time.Now()
	sessionContextTokens.Lock()
	pruneSessionContextLocked(now)
	sessionContextTokens.m[sessionID] = sessionContextEntry{tokens: tokens, at: now}
	persistContextTokens(clientSessionID, sessionID, tokens)
	sessionContextTokens.Unlock()
}

// noteStepContextTokens records the context size a step read.
func noteStepContextTokens(sessionID string, part *opencodePart) {
	noteStepContextTokensFor("", sessionID, part)
}

func noteStepContextTokensFor(clientSessionID, sessionID string, part *opencodePart) {
	if sessionID == "" || part == nil || part.Tokens == nil {
		return
	}
	if used := part.Tokens.Input + part.Tokens.Cache.Read + part.Tokens.Cache.Write; used > 0 {
		setSessionContextTokensFor(sessionID, clientSessionID, used)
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

func pruneCompactFailsLocked(now time.Time) {
	for id, at := range compactFails {
		if now.Sub(at) > compactFailTTL {
			delete(compactFails, id)
		}
	}
	over := len(compactFails) - compactFailMaxEntries
	if over <= 0 {
		return
	}
	oldest := make([]struct {
		id string
		at time.Time
	}, 0, len(compactFails))
	for id, at := range compactFails {
		oldest = append(oldest, struct {
			id string
			at time.Time
		}{id, at})
	}
	sort.Slice(oldest, func(i, j int) bool { return oldest[i].at.Before(oldest[j].at) })
	for i := 0; i < over; i++ {
		delete(compactFails, oldest[i].id)
	}
}

// compactDetachedServer starts a private server for the compaction and, when
// the turn used an external provider, registers a loopback proxy route owned
// by this compaction. The waiting HTTP request's own route may already be gone.
func compactDetachedServer(ctx context.Context, sessionID, uploads, workingDir string, env []string, input opencodeInput) error {
	compactEnv, compactCleanup, err := compactionEnv(input, workingDir, env)
	if err != nil {
		return err
	}
	defer compactCleanup()
	srv, err := startServer("", uploads, workingDir, compactEnv)
	if err != nil {
		return err
	}
	defer srv.close()
	return compactViaServer(ctx, srv, sessionID, nil, nil)
}

// compactionEnv returns env with a fresh provider route owned by the
// compaction when input carried an external provider. The real CA file stays
// with the proxy registration and never reaches the child env.
func compactionEnv(input opencodeInput, workingDir string, env []string) ([]string, func(), error) {
	cleanup := func() {}
	provider := cloneProviderConfig(input.CompactProvider)
	if provider == nil {
		return env, cleanup, nil
	}
	req := &openai.ChatCompletionRequest{
		WorkingDir:     workingDir,
		PermissionMode: input.PermissionMode,
		AddDirs:        input.AddDirs,
		EnvVars:        input.EnvVars,
		ProviderConfig: provider,
	}
	proxyCleanup, err := setupOpencodeProvider(req)
	if err != nil {
		return nil, nil, err
	}
	cleanup = proxyCleanup
	config, literals := buildTurnConfig(req, input.SystemFile)
	set := map[string]string{
		"OPENCODE_CONFIG_CONTENT": config,
		"COREMAN_EXT_API_KEY":     provider.ProxyNonce,
	}
	for k, v := range literals {
		set[k] = v
	}
	return withEnvValues(env, set, "COREMAN_CA_FILE"), cleanup, nil
}

// withEnvValues replaces the given keys in env and drops any listed keys.
func withEnvValues(env []string, set map[string]string, drop ...string) []string {
	dropSet := map[string]bool{}
	for _, k := range drop {
		dropSet[k] = true
	}
	out := make([]string, 0, len(env)+len(set))
	for _, e := range env {
		key, _, _ := strings.Cut(e, "=")
		if _, replaced := set[key]; replaced || dropSet[key] {
			continue
		}
		out = append(out, e)
	}
	keys := make([]string, 0, len(set))
	for k := range set {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		out = append(out, k+"="+set[k])
	}
	return out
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
	now := time.Now()
	pruneCompactFailsLocked(now)
	if job := compactJobs[input.Session]; job != nil {
		compactMu.Unlock()
		return job
	}
	if input.MaxContextTokens <= 0 || now.Sub(compactFails[input.Session]) < compactRetryAfter {
		compactMu.Unlock()
		return nil
	}
	used := sessionContextUsed(input.Session, input.SessionID)
	if used < input.MaxContextTokens {
		compactMu.Unlock()
		return nil
	}
	job := &compactJob{done: make(chan struct{})}
	compactJobs[input.Session] = job
	compactMu.Unlock()

	session := input.Session
	clientSession := input.SessionID
	uploads := input.Uploads
	envCopy := append([]string(nil), env...)
	log.Printf("[OPENCODE COMPACT] session=%s context %d/%d, compacting", session, used, input.MaxContextTokens)
	go func() {
		started := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), compactTimeout)
		err := runCompaction(ctx, session, uploads, workingDir, envCopy, input)
		cancel()
		compactMu.Lock()
		delete(compactJobs, session)
		if err != nil {
			now := time.Now()
			compactFails[session] = now
			pruneCompactFailsLocked(now)
			log.Printf("[OPENCODE COMPACT] session=%s failed after %s: %v", session, time.Since(started).Round(time.Second), err)
		} else {
			delete(compactFails, session)
			// A completed compaction reports the tokens fed INTO the summarizer (the
			// pre-compaction context), not what remains. Clearing the observation lets
			// the next real turn's step_finish record the actual post-compaction size.
			resetSessionContextTokensFor(session, clientSession, 0)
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
	var exited <-chan struct{}
	if srv != nil {
		exited = srv.exited
	}
	const serverExitedErr = "opencode server exited during compaction"

	// Snapshot existing compaction messages before starting a new compaction.
	preRaw, err := fetchSessionContext(ctx, srv, sessionID)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return fmt.Errorf("context before compaction: %w", err)
	}
	preEntries, err := collectCompactionMessages(preRaw)
	if err != nil {
		return fmt.Errorf("context before compaction: %w", err)
	}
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
		case <-exited:
			return errors.New(serverExitedErr)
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
	consecutivePollErrors := 0
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-exited:
			return errors.New(serverExitedErr)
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
				if errors.Is(r.err, errInvalidContextResponse) || errors.Is(r.err, errContextResponseTooLarge) {
					return r.err
				}
				consecutivePollErrors++
				if consecutivePollErrors >= maxConsecutivePollErrors {
					return fmt.Errorf("context poll failed %d consecutive times: %w", consecutivePollErrors, r.err)
				}
				continue
			}
			consecutivePollErrors = 0
			entries, err := collectCompactionMessages(r.raw)
			if err != nil {
				return err
			}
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
	return readContextResponse(resp.Body)
}

// readContextResponse reads at most maxContextBytes and reports an explicit
// error instead of silently truncating an oversized /context response.
func readContextResponse(r io.Reader) ([]byte, error) {
	raw, err := io.ReadAll(io.LimitReader(r, maxContextBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > maxContextBytes {
		return nil, errContextResponseTooLarge
	}
	return raw, nil
}

// compactionMessage is one compaction entry found in a /context response.
type compactionMessage struct {
	IDs    []string
	Status string
	Tokens int
}

// collectCompactionMessages walks a /context response deterministically:
// arrays in index order and object fields in sorted key order. Shapes across
// opencode builds differ, so a compaction entry is a message/part whose type,
// role, kind or name is "compaction", or an object carrying a "compaction"
// summary. Ids seen on enclosing messages are inherited by their parts.
func collectCompactionMessages(raw []byte) ([]compactionMessage, error) {
	var root any
	if err := json.Unmarshal(raw, &root); err != nil {
		return nil, fmt.Errorf("%w: %v", errInvalidContextResponse, err)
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
	return out, nil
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
	// Token usage object shape: input + cache.read + cache.write (the same
	// measure tracked from step_finish events).
	if tok, ok := m["tokens"].(map[string]any); ok {
		if n, ok := inputPlusCache(tok); ok {
			return n
		}
	}
	if usage, ok := m["usage"].(map[string]any); ok {
		if n, ok := inputPlusCache(usage); ok {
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

func inputPlusCache(tok map[string]any) (int, bool) {
	in, ok1 := numberFrom(tok, "input", "input_tokens", "inputTokens")
	if !ok1 {
		return 0, false
	}
	cacheRead, cacheWrite := 0, 0
	if cache, ok := tok["cache"].(map[string]any); ok {
		if n, ok := numberFrom(cache, "read", "read_tokens"); ok {
			cacheRead = n
		}
		if n, ok := numberFrom(cache, "write", "write_tokens"); ok {
			cacheWrite = n
		}
	} else {
		if n, ok := numberFrom(tok, "cache_read", "cache_read_tokens", "cacheRead", "cacheReadInputTokens"); ok {
			cacheRead = n
		}
		if n, ok := numberFrom(tok, "cache_write", "cache_write_tokens", "cacheWrite", "cacheCreationInputTokens"); ok {
			cacheWrite = n
		}
	}
	return in + cacheRead + cacheWrite, true
}
