package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// Compaction happens before a resumed turn when the session's latest observed
// context use has reached the caller's context limit. Without it Claude Code
// starts its own compaction mid-turn, which looks like a hang and leaves the
// turn's output delayed until it finishes. The compaction runs as its own
// `claude -p --resume <session> /compact` process, detached from the request
// that started it: a client that leaves does not interrupt it and the next
// turn waits for it (see sessionContextTokens / ensureCompaction).
//
// For limits of at least autoCompactWindowMin tokens the child process also
// gets CLAUDE_CODE_AUTO_COMPACT_WINDOW so Claude Code's own in-turn protection
// uses the same window; smaller or unset limits leave the environment alone.

const (
	compactTimeout       = 15 * time.Minute
	compactRetryAfter    = 30 * time.Minute
	compactingNotice     = "⏳ 对话内容较长，正在压缩上下文，请稍等…\n\n"
	autoCompactWindowMin = 100_000
	autoCompactWindowEnv = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
	// customCompactRatio is the share of the caller's max_context_tokens at
	// which the relay compacts before a turn. The CLI's own in-turn protection
	// (CLAUDE_CODE_AUTO_COMPACT_WINDOW) keeps the full limit as a 100% backstop.
	customCompactRatio = 0.85
	// sessionContextTTL and maxSessionContextEntries bound the in-memory maps
	// so a long-lived relay serving many sessions does not grow without limit.
	sessionContextTTL        = 7 * 24 * time.Hour
	maxSessionContextEntries = 2048
	contextTokensFile        = "context_tokens.json"
)

// driverCompactThreshold is the pre-turn compaction threshold for a caller's
// max_context_tokens: 85% of it, leaving headroom below the CLI's own in-turn
// auto-compaction limit. 0 when unset.
func driverCompactThreshold(maxContextTokens int) int {
	if maxContextTokens <= 0 {
		return 0
	}
	return int(customCompactRatio * float64(maxContextTokens))
}

// compactKeepalive paces the keepalive comments sent while a turn waits for
// compaction. Package var so tests can shorten it.
var compactKeepalive = 30 * time.Second

// sessionContextEntry is one session's latest observed context size and when
// it was recorded.
type sessionContextEntry struct {
	Tokens    int       `json:"tokens"`
	UpdatedAt time.Time `json:"updated_at"`
}

// sessionContextTokens holds, per session, the context size of the latest
// assistant call: input_tokens + cache_read_input_tokens +
// cache_creation_input_tokens. Zero/absent means unknown, which never triggers
// compaction. The latest value is persisted under the session's directory so
// it survives relay restarts and sandbox recreations.
var sessionContextTokens = struct {
	sync.Mutex
	m map[string]sessionContextEntry
}{m: map[string]sessionContextEntry{}}

// validSessionPathID reports whether sessionID can be a single path segment
// under the sessions root.
func validSessionPathID(sessionID string) bool {
	return sessionID != "" && sessionID != "." && sessionID != ".." && filepath.Base(sessionID) == sessionID && !strings.ContainsAny(sessionID, `/\`)
}

func contextTokensPath(sessionID string) string {
	if sessionStore == nil || !validSessionPathID(sessionID) {
		return ""
	}
	return filepath.Join(sessionStore.AbsDir(), sessionID, contextTokensFile)
}

// persistSessionContextTokens writes entry to disk. Best effort: a missing
// sessionStore, unwritable directory or rename failure is a no-op.
func persistSessionContextTokens(sessionID string, entry sessionContextEntry) {
	path := contextTokensPath(sessionID)
	if path == "" {
		return
	}
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return
	}
	data, err := json.Marshal(entry)
	if err != nil {
		return
	}
	// tmp+rename keeps a crash from leaving a truncated file.
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0600); err != nil {
		return
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
	}
}

func loadPersistedSessionContextTokens(sessionID string) (sessionContextEntry, bool) {
	var entry sessionContextEntry
	path := contextTokensPath(sessionID)
	if path == "" {
		return entry, false
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return entry, false
	}
	if err := json.Unmarshal(data, &entry); err != nil || entry.Tokens < 0 {
		return sessionContextEntry{}, false
	}
	return entry, true
}

// pruneSessionContextLocked drops entries older than sessionContextTTL and,
// when still over maxSessionContextEntries, the oldest ones. Caller holds
// sessionContextTokens.Lock.
func pruneSessionContextLocked(now time.Time) {
	m := sessionContextTokens.m
	for id, e := range m {
		if now.Sub(e.UpdatedAt) > sessionContextTTL {
			delete(m, id)
		}
	}
	if len(m) <= maxSessionContextEntries {
		return
	}
	type item struct {
		id string
		at time.Time
	}
	items := make([]item, 0, len(m))
	for id, e := range m {
		items = append(items, item{id, e.UpdatedAt})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].at.Before(items[j].at) })
	for _, it := range items[:len(items)-maxSessionContextEntries] {
		delete(m, it.id)
	}
}

func setSessionContextTokens(sessionID string, used int) {
	if sessionID == "" || used < 0 {
		return
	}
	now := time.Now()
	entry := sessionContextEntry{Tokens: used, UpdatedAt: now}
	sessionContextTokens.Lock()
	sessionContextTokens.m[sessionID] = entry
	pruneSessionContextLocked(now)
	sessionContextTokens.Unlock()
	persistSessionContextTokens(sessionID, entry)
}

func sessionContextUsed(sessionID string) int {
	if sessionID == "" {
		return 0
	}
	sessionContextTokens.Lock()
	entry, ok := sessionContextTokens.m[sessionID]
	sessionContextTokens.Unlock()
	if ok {
		return entry.Tokens
	}
	loaded, ok := loadPersistedSessionContextTokens(sessionID)
	if !ok {
		return 0
	}
	now := time.Now()
	sessionContextTokens.Lock()
	if cur, exists := sessionContextTokens.m[sessionID]; exists {
		sessionContextTokens.Unlock()
		return cur.Tokens
	}
	sessionContextTokens.m[sessionID] = loaded
	pruneSessionContextLocked(now)
	sessionContextTokens.Unlock()
	return loaded.Tokens
}

func resetSessionContextTokens(sessionID string, tokens int) {
	if sessionID == "" {
		return
	}
	if tokens < 0 {
		tokens = 0
	}
	entry := sessionContextEntry{Tokens: tokens, UpdatedAt: time.Now()}
	sessionContextTokens.Lock()
	sessionContextTokens.m[sessionID] = entry
	sessionContextTokens.Unlock()
	persistSessionContextTokens(sessionID, entry)
}

func contextTokensOf(u *claudeUsage) int {
	if u == nil {
		return 0
	}
	return u.InputTokens + u.CacheReadInputTokens + u.CacheCreationInputTokens
}

// noteAssistantContextUsage records the context size of a main-chain assistant
// message. Sub-agent messages (parent_tool_use_id set) carry their own context
// and are not the session's.
func noteAssistantContextUsage(sessionID string, ev *claudeEvent) {
	if sessionID == "" || ev == nil || ev.Type != "assistant" || ev.ParentToolUseID != "" || len(ev.Message) == 0 {
		return
	}
	var msg struct {
		Usage *claudeUsage `json:"usage"`
	}
	if json.Unmarshal(ev.Message, &msg) != nil || msg.Usage == nil {
		return
	}
	if used := contextTokensOf(msg.Usage); used > 0 {
		setSessionContextTokens(sessionID, used)
	}
}

// transcriptTailBytes is how much of a transcript's end is read first. Package
// var so tests can shorten it.
var transcriptTailBytes int64 = 1 << 20

// transcriptContextTokens recovers a session's context size from Claude Code's
// own transcript, for sessions this relay has no record of. A personal
// assistant's turn runs in a sandbox of its own that gets back only the
// transcript, never contextTokensFile. 0 means unknown.
func transcriptContextTokens(sessionID string, envVars map[string]string) int {
	if !validSessionPathID(sessionID) {
		return 0
	}
	dir := envVars["CLAUDE_CONFIG_DIR"]
	if dir == "" {
		dir = os.Getenv("CLAUDE_CONFIG_DIR")
	}
	if dir == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return 0
		}
		dir = filepath.Join(home, ".claude")
	}
	// The same session can have a transcript per working directory; the one
	// written last is current.
	paths, _ := filepath.Glob(filepath.Join(dir, "projects", "*", sessionID+".jsonl"))
	var latest string
	var latestAt time.Time
	for _, path := range paths {
		if info, err := os.Stat(path); err == nil && (latest == "" || info.ModTime().After(latestAt)) {
			latest, latestAt = path, info.ModTime()
		}
	}
	if latest == "" {
		return 0
	}
	f, err := os.Open(latest)
	if err != nil {
		return 0
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return 0
	}
	// The answer is normally near the end: read a tail, and more only when a
	// long run of tool results or images hides it.
	for size := transcriptTailBytes; ; size *= 4 {
		start := max(info.Size()-size, 0)
		data := make([]byte, info.Size()-start)
		if _, err := f.ReadAt(data, start); err != nil {
			return 0
		}
		lines := bytes.Split(data, []byte("\n"))
		if start > 0 {
			lines = lines[1:] // cut off at the front
		}
		for i := len(lines) - 1; i >= 0; i-- {
			if used, ok := transcriptLineContext(lines[i]); ok {
				return used
			}
		}
		if start == 0 {
			return 0
		}
	}
}

// transcriptLineContext is the context size one transcript line tells: that of
// a main-chain assistant message, or what a compaction left.
func transcriptLineContext(line []byte) (int, bool) {
	if !bytes.Contains(line, []byte(`"assistant"`)) && !bytes.Contains(line, []byte(`"compact_boundary"`)) {
		return 0, false
	}
	var entry struct {
		Type        string `json:"type"`
		Subtype     string `json:"subtype"`
		IsSidechain bool   `json:"isSidechain"`
		Message     struct {
			Usage *claudeUsage `json:"usage"`
		} `json:"message"`
		CompactMetadata struct {
			PostTokens int `json:"postTokens"`
		} `json:"compactMetadata"`
	}
	if json.Unmarshal(line, &entry) != nil || entry.IsSidechain {
		return 0, false
	}
	if entry.Type == "system" && entry.Subtype == "compact_boundary" {
		return entry.CompactMetadata.PostTokens, true
	}
	used := contextTokensOf(entry.Message.Usage)
	return used, entry.Type == "assistant" && used > 0
}

// withAutoCompactWindow adds CLAUDE_CODE_AUTO_COMPACT_WINDOW for limits large
// enough to rely on Claude Code's own in-turn protection. Unset or smaller
// limits leave the inherited environment untouched.
func withAutoCompactWindow(envVars map[string]string, maxContextTokens int) map[string]string {
	if maxContextTokens < autoCompactWindowMin {
		return envVars
	}
	out := make(map[string]string, len(envVars)+1)
	for k, v := range envVars {
		out[k] = v
	}
	out[autoCompactWindowEnv] = strconv.Itoa(maxContextTokens)
	return out
}

// maxContextTokensOf is the caller's requested context limit, 0 when unset or
// not positive.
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
	// runCompaction is swapped out in tests.
	runCompaction = compactViaClaudeCLI
)

// pruneCompactFailsLocked drops cooldown entries older than sessionContextTTL
// and, when still over maxSessionContextEntries, the oldest ones. Caller holds
// compactMu.
func pruneCompactFailsLocked(now time.Time) {
	for id, at := range compactFails {
		if now.Sub(at) > sessionContextTTL {
			delete(compactFails, id)
		}
	}
	if len(compactFails) <= maxSessionContextEntries {
		return
	}
	type item struct {
		id string
		at time.Time
	}
	items := make([]item, 0, len(compactFails))
	for id, at := range compactFails {
		items = append(items, item{id, at})
	}
	sort.Slice(items, func(i, j int) bool { return items[i].at.Before(items[j].at) })
	for _, it := range items[:len(items)-maxSessionContextEntries] {
		delete(compactFails, it.id)
	}
}

// compactionJobFor returns the running compaction for a resumed session or
// starts one when the session's latest context use has reached
// maxContextTokens. Fresh sessions, forks and calls without a limit or without
// an existing usage record return nil (a running job is still joined).
func compactionJobFor(args []string, sessionID, workingDir, model string, maxContextTokens int, envVars map[string]string) *compactJob {
	if sessionID == "" || !hasArg(args, "--resume") || hasArg(args, "--fork-session") {
		return nil
	}
	return ensureCompaction(sessionID, workingDir, model, maxContextTokens, envVars, managedArgs(args)...)
}

// managedArgs is the part of a managed assistant turn's args that keeps the
// project's own settings, hooks and MCP servers out. The compaction before the
// turn runs in the same directory and needs the same limits. Other turns have
// none.
func managedArgs(args []string) []string {
	if !hasArg(args, "--strict-mcp-config") {
		return nil
	}
	out := []string{"--strict-mcp-config"}
	for i := 0; i+1 < len(args); i++ {
		switch args[i] {
		case "--setting-sources", "--settings", "--disallowedTools":
			out = append(out, args[i], args[i+1])
			i++
		}
	}
	return out
}

// ensureCompaction returns the compaction running on sessionID, first starting
// one when the session's latest context use has reached maxContextTokens. nil
// means the session is ready for a turn now. A failed compaction keeps the
// session from waiting on another failing attempt for compactRetryAfter.
func ensureCompaction(sessionID, workingDir, model string, maxContextTokens int, envVars map[string]string, extraArgs ...string) *compactJob {
	if sessionID == "" {
		return nil
	}
	compactMu.Lock()
	if job := compactJobs[sessionID]; job != nil {
		compactMu.Unlock()
		return job
	}
	if maxContextTokens <= 0 || time.Since(compactFails[sessionID]) < compactRetryAfter {
		compactMu.Unlock()
		return nil
	}
	threshold := driverCompactThreshold(maxContextTokens)
	used := sessionContextUsed(sessionID)
	if used == 0 {
		used = transcriptContextTokens(sessionID, envVars)
	}
	if used < threshold {
		compactMu.Unlock()
		return nil
	}
	job := &compactJob{done: make(chan struct{})}
	compactJobs[sessionID] = job
	compactMu.Unlock()
	log.Printf("[CLAUDE COMPACT] session_id=%s context %d/%d (threshold %d), compacting", sessionID, used, maxContextTokens, threshold)
	go func() {
		started := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), compactTimeout)
		postTokens, err := runCompaction(ctx, sessionID, workingDir, model, envVars, extraArgs...)
		cancel()
		compactMu.Lock()
		delete(compactJobs, sessionID)
		if err != nil {
			compactFails[sessionID] = time.Now()
			pruneCompactFailsLocked(time.Now())
			log.Printf("[CLAUDE COMPACT] session_id=%s failed after %s: %v", sessionID, time.Since(started).Round(time.Second), err)
		} else {
			log.Printf("[CLAUDE COMPACT] session_id=%s done in %s", sessionID, time.Since(started).Round(time.Second))
			resetSessionContextTokens(sessionID, postTokens)
			if postTokens >= threshold {
				// The summary cannot shrink below the configured threshold
				// (e.g. the system prompt alone is larger). Cool down instead
				// of compacting on every following turn.
				compactFails[sessionID] = time.Now()
				pruneCompactFailsLocked(time.Now())
				log.Printf("[CLAUDE COMPACT] session_id=%s post_tokens %d still >= threshold %d; cooling down", sessionID, postTokens, threshold)
			} else {
				delete(compactFails, sessionID)
			}
		}
		compactMu.Unlock()
		close(job.done)
	}()
	return job
}

// awaitCompaction blocks until job finishes, calling keepalive every
// compactKeepalive. false means the client left first; the compaction itself
// keeps going for the next turn.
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

// compactViaClaudeCLI runs one compaction in a detached `claude -p` process on
// the session. It returns the post-compaction token count reported by the
// compact_boundary event, or 0 when the CLI did not report one. The turn's
// cleaned environment and working directory apply, so the compaction sees the
// same model, credentials and project context as the turn it precedes.
// extraArgs are the turn's own limits (see managedArgs).
func compactViaClaudeCLI(ctx context.Context, sessionID, workingDir, model string, envVars map[string]string, extraArgs ...string) (int, error) {
	args := []string{"-p", "/compact", "--resume", sessionID, "--output-format", "stream-json", "--verbose"}
	if model != "" {
		args = append(args, "--model", model)
	}
	if takesPromptSnapshot() {
		args = append(args, "--system-prompt-snapshot", "off")
	}
	args = append(args, extraArgs...)
	cmd := exec.Command("claude", args...)
	proc.SetNewProcessGroup(cmd)
	cmd.Env = cleanEnv(envVars)
	if workingDir != "" {
		cmd.Dir = workingDir
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return 0, fmt.Errorf("failed to create stdout pipe: %v", err)
	}
	if err := proc.Start(cmd); err != nil {
		return 0, fmt.Errorf("failed to start claude: %v", err)
	}
	waitDone := make(chan struct{})
	go func() {
		select {
		case <-ctx.Done():
			proc.KillGroup(cmd)
		case <-waitDone:
		}
	}()
	postTokens := 0
	var resultErr string
	readErr := proc.ReadLines(stdout, func() { proc.InterruptGroup(cmd) }, func() { proc.KillGroup(cmd) }, func(raw []byte) {
		line := strings.TrimSpace(string(raw))
		if line == "" || !strings.HasPrefix(line, "{") {
			return
		}
		var ev struct {
			Type            string `json:"type"`
			Subtype         string `json:"subtype"`
			IsError         bool   `json:"is_error"`
			Result          string `json:"result"`
			CompactMetadata *struct {
				PostTokens *int `json:"post_tokens"`
			} `json:"compact_metadata"`
		}
		if json.Unmarshal([]byte(line), &ev) != nil {
			return
		}
		if ev.Type == "system" && ev.Subtype == "compact_boundary" && ev.CompactMetadata != nil && ev.CompactMetadata.PostTokens != nil {
			if v := *ev.CompactMetadata.PostTokens; v >= 0 {
				postTokens = v
			}
		}
		if ev.Type == "result" && (ev.IsError || strings.HasPrefix(ev.Subtype, "error")) {
			reason := ev.Result
			if reason == "" {
				reason = ev.Subtype
			}
			if reason == "" {
				reason = "compaction failed"
			}
			resultErr = openai.Truncate(openai.RedactCollaborationToken(reason, envVars), 200)
		}
	})
	waitErr := proc.Wait(cmd)
	close(waitDone)
	if ctx.Err() != nil {
		return 0, ctx.Err()
	}
	if waitErr != nil {
		detail := ""
		if s := strings.TrimSpace(stderr.String()); s != "" {
			lines := strings.Split(s, "\n")
			last := strings.TrimSpace(lines[len(lines)-1])
			if openai.PersonalPrivate(envVars) {
				last = openai.PrivateContentPreview(last, 0, true)
			}
			detail = ": " + openai.Truncate(openai.RedactCollaborationToken(last, envVars), 200)
		}
		return 0, fmt.Errorf("claude compaction failed: %v%s", waitErr, detail)
	}
	if readErr != nil {
		return 0, fmt.Errorf("claude compaction output: %v", readErr)
	}
	if resultErr != "" {
		return 0, fmt.Errorf("claude compaction failed: %s", resultErr)
	}
	return postTokens, nil
}
