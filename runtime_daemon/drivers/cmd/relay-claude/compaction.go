package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"os/exec"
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
)

// compactKeepalive paces the keepalive comments sent while a turn waits for
// compaction. Package var so tests can shorten it.
var compactKeepalive = 30 * time.Second

// sessionContextTokens holds, per session, the context size of the latest
// assistant call: input_tokens + cache_read_input_tokens +
// cache_creation_input_tokens. Zero/absent means unknown, which never triggers
// compaction.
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

// compactionJobFor returns the running compaction for a resumed session or
// starts one when the session's latest context use has reached
// maxContextTokens. Fresh sessions, forks and calls without a limit or without
// an existing usage record return nil (a running job is still joined).
func compactionJobFor(args []string, sessionID, workingDir, model string, maxContextTokens int, envVars map[string]string) *compactJob {
	if sessionID == "" || !hasArg(args, "--resume") || hasArg(args, "--fork-session") {
		return nil
	}
	return ensureCompaction(sessionID, workingDir, model, maxContextTokens, envVars)
}

// ensureCompaction returns the compaction running on sessionID, first starting
// one when the session's latest context use has reached maxContextTokens. nil
// means the session is ready for a turn now. A failed compaction keeps the
// session from waiting on another failing attempt for compactRetryAfter.
func ensureCompaction(sessionID, workingDir, model string, maxContextTokens int, envVars map[string]string) *compactJob {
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
	used := sessionContextUsed(sessionID)
	if used < maxContextTokens {
		compactMu.Unlock()
		return nil
	}
	job := &compactJob{done: make(chan struct{})}
	compactJobs[sessionID] = job
	compactMu.Unlock()
	log.Printf("[CLAUDE COMPACT] session_id=%s context %d/%d, compacting", sessionID, used, maxContextTokens)
	go func() {
		started := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), compactTimeout)
		postTokens, err := runCompaction(ctx, sessionID, workingDir, model, envVars)
		cancel()
		compactMu.Lock()
		delete(compactJobs, sessionID)
		if err != nil {
			compactFails[sessionID] = time.Now()
			log.Printf("[CLAUDE COMPACT] session_id=%s failed after %s: %v", sessionID, time.Since(started).Round(time.Second), err)
		} else {
			log.Printf("[CLAUDE COMPACT] session_id=%s done in %s", sessionID, time.Since(started).Round(time.Second))
			resetSessionContextTokens(sessionID, postTokens)
			if postTokens >= maxContextTokens {
				// The summary cannot shrink below the configured limit (e.g.
				// the system prompt alone is larger). Cool down instead of
				// compacting on every following turn.
				compactFails[sessionID] = time.Now()
				log.Printf("[CLAUDE COMPACT] session_id=%s post_tokens %d still >= limit %d; cooling down", sessionID, postTokens, maxContextTokens)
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
func compactViaClaudeCLI(ctx context.Context, sessionID, workingDir, model string, envVars map[string]string) (int, error) {
	args := []string{"-p", "/compact", "--resume", sessionID, "--output-format", "stream-json", "--verbose"}
	if model != "" {
		args = append(args, "--model", model)
	}
	if takesPromptSnapshot() {
		args = append(args, "--system-prompt-snapshot", "off")
	}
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
