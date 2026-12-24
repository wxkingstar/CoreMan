package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// firstLineTimeout bounds how long a freshly-started claude process may stay
// completely silent on stdout. A CLI that hangs before its first stream-json
// line (bad binary on PATH, wedged auto-updater, dead proxy) used to stall the
// request until the client's own read timeout killed the connection; the
// watchdog kills it instead so the failure is fast and visible. Must stay
// below the upstream client's idle timeout (API client: sock_read=120s).
// Overridable via RELAY_FIRST_LINE_TIMEOUT_SECS; package var so tests can
// shorten it.
var firstLineTimeout = 90 * time.Second

// cleanEnv returns the current environment with CLAUDECODE removed (the
// claude CLI uses this to detect being run inside another Claude session;
// stripping it lets us run the CLI as a normal subprocess), plus any extra
// KEY=VALUE pairs from the request. Per-task MCP credentials never come from
// the relay's own environment, and the Feishu and WeCom personal ones each
// reach only a turn that mounts that server.
func cleanEnv(extra map[string]string) []string {
	providerTurn := hasClaudeProviderEnv(extra)
	var env []string
	for _, e := range os.Environ() {
		if providerTurn && (strings.HasPrefix(e, "CLAUDE_CODE_OAUTH_TOKEN=") || strings.HasPrefix(e, "ANTHROPIC_BASE_URL=") || strings.HasPrefix(e, "ANTHROPIC_AUTH_TOKEN=") || strings.HasPrefix(e, "ANTHROPIC_API_KEY=")) {
			continue
		}
		if !strings.HasPrefix(e, "CLAUDECODE=") && !strings.HasPrefix(e, "COREMAN_COLLABORATION_") && !strings.HasPrefix(e, "COREMAN_BOT_HELP_") && !strings.HasPrefix(e, "COREMAN_FEISHU_PERSONAL_") && !strings.HasPrefix(e, "COREMAN_FEISHU_DOCS_") && !strings.HasPrefix(e, "COREMAN_WECOM_PERSONAL_") && !strings.HasPrefix(e, "COREMAN_SYSTEMS_MCP_") && !strings.HasPrefix(e, "COREMAN_SYSTEM_MCP") {
			env = append(env, e)
		}
	}
	feishu := openai.FeishuPersonalEnabled(extra)
	wecom := openai.WecomPersonalEnabled(extra)
	docs := openai.FeishuDocsEnabled(extra)
	for k, v := range extra {
		if providerTurn && (strings.HasPrefix(k, "CLAUDE_CODE_OAUTH_TOKEN") || strings.HasPrefix(k, "ANTHROPIC_")) {
			// The provider values are appended from this map below, so drop
			// any request-supplied override and keep them authoritative.
			if k != "ANTHROPIC_BASE_URL" && k != "ANTHROPIC_AUTH_TOKEN" && k != "ANTHROPIC_API_KEY" {
				continue
			}
		}
		if (strings.HasPrefix(k, "COREMAN_FEISHU_PERSONAL_") && !feishu) || (strings.HasPrefix(k, "COREMAN_WECOM_PERSONAL_") && !wecom) || (strings.HasPrefix(k, "COREMAN_FEISHU_DOCS_") && !docs) {
			continue
		}
		env = append(env, k+"="+v)
	}
	return append(env, todoToolsEnv)
}

func hasArg(args []string, flag string) bool {
	for _, a := range args {
		if a == flag {
			return true
		}
	}
	return false
}

// sessionArg returns this turn's session id: --session-id when present (a
// fork resumes the source but writes the new id), otherwise --resume.
func sessionArg(args []string) string {
	for _, flag := range []string{"--session-id", "--resume"} {
		for i, a := range args {
			if a == flag && i+1 < len(args) {
				return args[i+1]
			}
		}
	}
	return ""
}

func replaceArg(args []string, old, new string) []string {
	result := make([]string, len(args))
	copy(result, args)
	for i, a := range result {
		if a == old {
			result[i] = new
			break
		}
	}
	return result
}

// buildClaudeArgs assembles `claude` CLI flags from the OpenAI-shaped request.
// stdinData is the prompt body that should be piped on stdin.
func buildClaudeArgs(req *openai.ChatCompletionRequest, model string, prompt []promptBlock, systemPrompt string) (args []string, stdinData string) {
	if req.ProviderConfig != nil && req.ProviderConfig.ModelID != "" {
		model = req.ProviderConfig.ModelID
	}
	if systemPrompt != "" {
		args = append(args, "--append-system-prompt", systemPrompt)
	}
	if req.SystemPromptFile != "" {
		args = append(args, "--append-system-prompt-file", req.SystemPromptFile)
	}
	if (systemPrompt != "" || req.SystemPromptFile != "") && takesPromptSnapshot() {
		// A resumed session gets this prompt, not its first turn's (see cli.go).
		args = append(args, "--system-prompt-snapshot", "off")
	}
	// CoreMan's MCP servers are mounted on top of the bot's own tools, each
	// only when this turn carries its credentials. The token stays in the
	// environment; the CLI expands ${..._TOKEN} in the header itself.
	servers := map[string]any{}
	var denied []string
	if req.ManagedAssistant {
		args = append(args, "--strict-mcp-config", "--setting-sources", "user")
		denied = append(denied, "WebSearch", "WebFetch")
	}
	for _, cfg := range []struct {
		name, prefix string
		enabled      bool
	}{
		{"coreman_collaboration", "COREMAN_COLLABORATION", strings.TrimSpace(req.EnvVars["COREMAN_COLLABORATION_URL"]) != "" && strings.TrimSpace(req.EnvVars["COREMAN_COLLABORATION_TOKEN"]) != ""},
		{"coreman_feishu_personal", "COREMAN_FEISHU_PERSONAL", openai.FeishuPersonalEnabled(req.EnvVars)},
		{"coreman_wecom_personal", "COREMAN_WECOM_PERSONAL", openai.WecomPersonalEnabled(req.EnvVars)},
		{"coreman_feishu_docs", "COREMAN_FEISHU_DOCS", openai.FeishuDocsEnabled(req.EnvVars)},
		{"coreman_systems", "COREMAN_SYSTEMS_MCP", openai.SystemsCatalogEnabled(req.EnvVars)},
	} {
		if cfg.enabled {
			servers[cfg.name] = map[string]any{"type": "http", "url": strings.TrimSpace(req.EnvVars[cfg.prefix+"_URL"]), "headers": map[string]string{"Authorization": "Bearer ${" + cfg.prefix + "_TOKEN}"}}
		} else {
			// Deny a stale server even if a resumed session or local config remembers it.
			denied = append(denied, "mcp__"+cfg.name)
		}
	}
	// Business systems served as MCP servers, each with the speaker's own
	// token for this turn; a system whose token was not issued is denied.
	for _, m := range openai.SystemMCPs(req.EnvVars) {
		name := openai.SystemMCPName(m.Key)
		if m.URL != "" {
			servers[name] = map[string]any{"type": "http", "url": m.URL, "headers": map[string]string{"Authorization": "Bearer ${" + openai.SystemMCPTokenEnv(m.Key) + "}"}}
		} else {
			denied = append(denied, "mcp__"+name)
		}
	}
	if len(servers) > 0 {
		config, _ := json.Marshal(map[string]any{"mcpServers": servers})
		args = append(args, "--mcp-config", string(config))
	}
	if len(denied) > 0 {
		args = append(args, "--disallowedTools", strings.Join(denied, ","))
	}
	args = append(args, "--model", model)
	args = append(args, "--verbose")
	args = append(args, "--output-format", "stream-json")
	args = append(args, "--include-partial-messages")
	// Headless Claude only exposes AskUserQuestion when a host handles prompts.
	// The SSE translator forwards the question and stops this turn; CoreMan
	// validates the card reply and resumes with the user answer.
	args = append(args, "--input-format", "stream-json", "--permission-prompt-tool", "stdio")

	permMode := "bypassPermissions"
	if req.PermissionMode != "" {
		permMode = req.PermissionMode
	}
	args = append(args, "--permission-mode", permMode)

	if req.AllowedTools != "" {
		args = append(args, "--allowedTools", req.AllowedTools)
	}
	for _, dir := range req.AddDirs {
		if dir != "" {
			args = append(args, "--add-dir", dir)
		}
	}

	maxTurns := 20
	if req.MaxTurns != nil {
		maxTurns = *req.MaxTurns
	}
	args = append(args, "--max-turns", openai.FmtInt(maxTurns))

	if req.Effort != "" {
		args = append(args, "--effort", req.Effort)
	}
	if req.Settings != "" {
		args = append(args, "--settings", req.Settings)
	}
	if req.SessionID != "" {
		args = append(args, "--resume", req.SessionID)
	}
	return args, userMessageLine(prompt, "")
}

// userMessageLine is one stream-json user message line for claude's stdin. A
// uuid makes its echo recognizable (see steer.go).
func userMessageLine(prompt []promptBlock, uuid string) string {
	// A text-only turn stays a plain string; blocks are needed only for images.
	var content any = prompt
	switch {
	case len(prompt) == 0:
		content = ""
	case len(prompt) == 1 && prompt[0].Type == "text":
		content = prompt[0].Text
	}
	message := map[string]any{
		"type":    "user",
		"message": map[string]any{"role": "user", "content": content},
	}
	if uuid != "" {
		message["uuid"] = uuid
	}
	input, _ := json.Marshal(message)
	return string(input) + "\n"
}

// launchClaude starts a `claude` subprocess and returns its stdout-line
// channel along with a stderr-completion signal. The channel closes after
// cmd.Wait. sessErrCh receives the exit result and whether the "No conversation
// found" marker was seen — used to drive the resume-retry path. watchdogTimeout is
// passed by value (callers snapshot firstLineTimeout synchronously) so the
// watchdog goroutine never reads the package var concurrently.
type claudeProcessResult struct {
	SessionMissing bool
	// Fork failures (see nextAttempt): the target id already exists, or the
	// turn point was rejected (hidden flag unknown, or the entry is gone).
	SessionInUse bool
	BadTurnPoint bool
	Err          error
}

// retryable reports a failure that nextAttempt knows how to retry.
func (r claudeProcessResult) retryable() bool {
	return r.SessionMissing || r.SessionInUse || r.BadTurnPoint
}

// maxRunAttempts bounds one turn's retries (resume miss → fork → fork without
// its turn point → fresh), so no combination of failures can loop.
const maxRunAttempts = 4

// Expose fixed diagnostic codes, never arbitrary stderr (which may contain
// prompts, credentials, paths or personal data).
func claudeStderrReason(line string) string {
	line = strings.ToLower(line)
	switch {
	case strings.Contains(line, "session has expired"), strings.Contains(line, "oauth session expired"):
		return "session_expired: Claude login session has expired"
	case strings.Contains(line, "account is on hold"), strings.Contains(line, "account_on_hold"):
		return "account_on_hold: Claude account is on hold"
	case strings.Contains(line, "not logged in"), strings.Contains(line, "failed to authenticate"):
		return "authentication_error: Claude authentication failed"
	}
	return ""
}

// launchClaude starts claude and writes the first message. With keepStdin the
// stdin pipe stays open after it (see claudeProc); otherwise stdin ends right
// after the message, as it always did.
func launchClaude(args []string, prompt, workingDir string, envVars map[string]string, watchdogTimeout time.Duration, keepStdin bool) (*claudeProc, <-chan string, <-chan claudeProcessResult, error) {
	if keepStdin {
		args = append(args[:len(args):len(args)], "--replay-user-messages")
	}
	cmd := exec.Command("claude", args...)
	// Own process group so KillGroup can reap the whole tree (node wrapper +
	// native claude binary) instead of orphaning the native child.
	proc.SetNewProcessGroup(cmd)
	cmd.Env = cleanEnv(envVars)
	if workingDir != "" {
		cmd.Dir = workingDir
	}
	p := &claudeProc{cmd: cmd, tasks: newBGTracker(), exited: make(chan struct{})}
	if keepStdin {
		stdin, err := cmd.StdinPipe()
		if err != nil {
			return nil, nil, nil, fmt.Errorf("failed to create stdin pipe: %v", err)
		}
		p.stdin = stdin
	} else {
		cmd.Stdin = strings.NewReader(prompt)
	}

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return nil, nil, nil, fmt.Errorf("failed to create stdout pipe: %v", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, nil, nil, fmt.Errorf("failed to create stderr pipe: %v", err)
	}
	if err := proc.Start(cmd); err != nil {
		if p.stdin != nil {
			p.stdin.Close()
		}
		return nil, nil, nil, fmt.Errorf("failed to start claude: %v", err)
	}
	if p.stdin != nil {
		// The first message is written off the caller's goroutine: a large
		// message (base64 images) can exceed the pipe buffer.
		// Holding writeMu from here keeps it ahead of any other line.
		p.turnOpen = true
		p.writeMu.Lock()
		go func() {
			defer p.writeMu.Unlock()
			if _, err := io.WriteString(p.stdin, prompt); err != nil {
				log.Printf("writing first message to claude stdin: %v", err)
			}
		}()
	}

	sessErrCh := make(chan claudeProcessResult, 1)
	var sessionMissing, sessionInUse, badTurnPoint bool
	var failureReason string
	var stderrDone sync.WaitGroup
	stderrDone.Add(1)
	go func() {
		defer stderrDone.Done()
		s := bufio.NewScanner(stderrPipe)
		// Same oversize-line guard as stdout: a single >64KB stderr line (node
		// dumping a response body) would end the scan early, losing the
		// "No conversation found" marker that gates the resume retry, and
		// leaving the pipe undrained — a child blocked writing stderr never
		// exits, so stdout never EOFs and the sniff stalls.
		s.Buffer(make([]byte, 0, 64*1024), 8*1024*1024)
		found := false
		private := openai.PersonalPrivate(envVars)
		for s.Scan() {
			line := s.Text()
			if reason := claudeStderrReason(line); reason != "" {
				failureReason = reason
			}
			// Personal turns resume sessions too: match the marker on the raw
			// line, and keep only the private preview out of the log.
			if strings.Contains(line, "No conversation found with session ID") {
				found = true
			}
			if strings.Contains(line, "is already in use") {
				sessionInUse = true
			}
			if strings.Contains(line, "No message found with message.uuid of") ||
				strings.Contains(line, "--resume-session-at") {
				badTurnPoint = true
			}
			logged := openai.RedactCollaborationToken(line, envVars)
			if private {
				logged = openai.PrivateContentPreview(logged, 0, true)
			}
			log.Printf("Claude stderr: %s", logged)
		}
		if err := s.Err(); err != nil {
			log.Printf("Claude stderr scanner error: %v", err)
			io.Copy(io.Discard, stderrPipe) //nolint:errcheck // backstop drain
		}
		sessionMissing = found
	}()

	// First-line watchdog: a CLI that never prints a single stdout line (bad
	// binary hijacking PATH, wedged auto-updater, dead proxy — the claude04
	// incident) used to hang the request until the upstream client's own read
	// timeout killed the connection. Kill it ourselves so the failure is fast
	// and carries a diagnosable error. Disarmed by the first scanned line, or
	// by process exit (zero-output crash needs no kill).
	firstLineSeen := make(chan struct{})
	var disarmOnce sync.Once
	disarm := func() { disarmOnce.Do(func() { close(firstLineSeen) }) }
	go func() {
		timer := time.NewTimer(watchdogTimeout)
		defer timer.Stop()
		select {
		case <-firstLineSeen:
		case <-timer.C:
			log.Printf("first-line watchdog: claude silent on stdout for %s, killing process group%s", watchdogTimeout, openai.ArgsLogSuffix(args))
			proc.KillGroup(cmd)
		}
	}()

	lines := make(chan string, 128)
	go func() {
		defer close(lines)
		s := bufio.NewScanner(stdoutPipe)
		// 8MB cap, same as channel.go's drainStdout: a single stream-json line
		// (e.g. a result event with large tool output) can exceed 1MB, and
		// bufio.ErrTooLong would silently truncate the stream mid-turn.
		s.Buffer(make([]byte, 0, 64*1024), 8*1024*1024)
		for s.Scan() {
			disarm()
			line := s.Text()
			if p.stdin != nil && !p.observe(line) {
				continue
			}
			lines <- line
		}
		// stdout EOF: the process has closed stdout, the watchdog's job is
		// over. Disarm BEFORE cmd.Wait() reaps the child — a timer firing in
		// the reap window would KillGroup a possibly-recycled PID (the same
		// hazard proc.WatchDisconnect defends against).
		disarm()
		if err := s.Err(); err != nil {
			// bufio.ErrTooLong (line > 8MB) or a read error: the stream ends
			// early and the caller may never see a result event (see
			// EmitFinishIfNoResult for the downstream mitigation).
			log.Printf("Claude stdout scanner error (stream truncated): %v", err)
		}
		stderrDone.Wait()
		waitErr := proc.Wait(cmd)
		if waitErr != nil {
			log.Printf("Claude command error: %v", waitErr)
			waitErr = fmt.Errorf("Claude process failed (exit code %d)", cmd.ProcessState.ExitCode())
			if failureReason != "" {
				waitErr = fmt.Errorf("%s: %w", failureReason, waitErr)
			}
		}
		p.markExited(waitErr)
		sessErrCh <- claudeProcessResult{SessionMissing: sessionMissing, SessionInUse: sessionInUse, BadTurnPoint: badTurnPoint, Err: waitErr}
	}()

	return p, lines, sessErrCh, nil
}

// lastOutputNote summarizes the trailing non-empty stdout line (node stack
// traces, wrapper banners printed to stdout) for zero-event error messages —
// otherwise the real failure text would be silently discarded and the error
// would claim "no output" while output existed.
func lastOutputNote(buffered []string) string {
	for i := len(buffered) - 1; i >= 0; i-- {
		line := strings.TrimSpace(buffered[i])
		if line == "" {
			continue
		}
		return fmt.Sprintf("; last output: %s", openai.Truncate(line, 200))
	}
	return ""
}

// procHandle publishes the currently-running claude process to the HTTP
// handler and coordinates cancellation with the producer goroutine, which may
// still be launching (or, on the resume path, re-launching) processes when the
// client disconnects. All access goes through the mutex: an unsynchronized
// **exec.Cmd would be both a data race (the handler's pre-ready disconnect
// read races the producer's assignment) and a TOCTOU — a --session-id retry
// launched just after the handler aborted would become an unkillable orphan
// running the user's full prompt to completion.
type procHandle struct {
	mu      sync.Mutex
	cmd     *exec.Cmd
	proc    *claudeProc
	aborted bool
}

// publish records a freshly-launched process. Returns false when the handler
// has already aborted — the caller must kill the newcomer and stop instead of
// proceeding (this closes the launch-after-abort orphan window).
func (h *procHandle) publish(p *claudeProc) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.aborted {
		return false
	}
	h.cmd = p.cmd
	h.proc = p
	return true
}

// current returns the published process (nil before the first launch).
func (h *procHandle) current() *claudeProc {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.proc
}

// abort marks the request as cancelled and returns the process to kill. A nil
// return means the producer is between launches; its next publish will return
// false and it kills the newcomer itself.
func (h *procHandle) abort() *exec.Cmd {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.aborted = true
	return h.cmd
}

// startClaudeStream wraps launchClaude with auto-retry on resume failure.
// If --resume produced no real content because the session is actually
// missing (stderr marker), it retries the whole command (see missingRetry).
//
// ready signals when claude produced its first usable output (or definitively
// failed); the handler sends SSE headers before that and uses the returned
// procHandle to kill the current process on disconnect.
func startClaudeStream(args []string, prompt, workingDir string, envVars map[string]string) (<-chan string, <-chan error, *procHandle) {
	return startClaudeStreamOpts(args, prompt, workingDir, envVars, false)
}

// startClaudeStreamOpts is startClaudeStream with the stdin mode: keepStdin
// keeps each launched process's stdin open for later messages (live sessions).
func startClaudeStreamOpts(args []string, prompt, workingDir string, envVars map[string]string, keepStdin bool) (<-chan string, <-chan error, *procHandle) {
	lines := make(chan string, 128)
	ready := make(chan error, 1)
	handle := &procHandle{}

	// Snapshot synchronously: the goroutine below (and the watchdog goroutines
	// it spawns) must not read the package var concurrently with anyone
	// mutating it (tests).
	watchdogTimeout := firstLineTimeout

	go func() {
		defer close(lines)

		p, innerLines, sessErrCh, err := launchClaude(args, prompt, workingDir, envVars, watchdogTimeout, keepStdin)
		if err != nil {
			ready <- err
			return
		}
		cmd := p.cmd
		if !handle.publish(p) {
			proc.KillGroup(cmd)
			go func() { <-sessErrCh }()
			for range innerLines {
			}
			ready <- fmt.Errorf("request cancelled during claude startup")
			return
		}

		// A resume run is sniffed; a missing session is retried (see missingRetry),
		// and a retry that resumes again (a fork) is sniffed the same way.
		attempts := 0
		for hasArg(args, "--resume") {
			// Sniff the resume run. Everything is buffered — never discarded:
			// an early result event carries the error text (API error / rate
			// limit / auth failure) and the turn's usage, and dropping it used
			// to bypass the translator's error transparency and answer with a
			// delayed empty 200 stream ("未生成文本回复" downstream).
			var buffered []string
			gotContent := false
			sawResult := false

			// Sniff deadline: the first-line watchdog disarms on the very
			// first stdout line, but a resume run prints its init event
			// locally before any API call — a CLI that hangs after that (dead
			// proxy, wedged retry loop) would stall the sniff forever, and the
			// pre-ready keepalives now hide the stall from the client's own
			// idle timeout. Pause this deadline during explicit compaction,
			// then give the next API call a fresh budget when compaction ends.
			// HTTP disconnects and the upstream total deadline still apply.
			sniffTimer := time.NewTimer(watchdogTimeout)
			sniffDeadline := sniffTimer.C
			compacting := false
		sniff:
			for {
				var line string
				var lok bool
				select {
				case line, lok = <-innerLines:
				case <-sniffDeadline:
					log.Printf("resume sniff watchdog: no content/result within %s, killing process group%s", watchdogTimeout, openai.ArgsLogSuffix(args))
					proc.KillGroup(cmd)
					continue // the kill closes stdout shortly; drain to EOF
				}
				if !lok {
					break sniff
				}
				buffered = append(buffered, line)
				var evt struct {
					Type    string          `json:"type"`
					Subtype string          `json:"subtype"`
					Status  json.RawMessage `json:"status"`
					Replay  bool            `json:"isReplay"`
				}
				if json.Unmarshal([]byte(line), &evt) != nil {
					continue
				}
				if evt.Replay {
					continue // our own message echoed, not content
				}
				if evt.Type == "init" || evt.Type == "system" {
					if evt.Type == "system" {
						if evt.Subtype == "status" && string(evt.Status) == `"compacting"` {
							sniffTimer.Stop()
							sniffDeadline = nil
							compacting = true
						} else if compacting && !sawResult && (evt.Subtype == "compact_boundary" ||
							(evt.Subtype == "status" && string(evt.Status) == "null")) {
							sniffTimer.Reset(watchdogTimeout)
							sniffDeadline = sniffTimer.C
							compacting = false
						}
					}
					continue
				}
				if evt.Type == "result" {
					// Result before any content. Usually the run is over, but
					// not always: a background-task notification queued from
					// the previous turn ends in a content-less result and the
					// real turn follows in the same process. Keep sniffing so
					// the first content after it streams live instead of being
					// buffered until exit (which waits up to 10 minutes for
					// background subagents). No deadline from here on: the
					// process already answered, and a quiet tail is that
					// background wait, not a hang.
					sawResult = true
					sniffTimer.Stop()
					sniffDeadline = nil
					continue
				}
				gotContent = true
				break sniff
			}
			sniffTimer.Stop()

			if gotContent {
				go func() { <-sessErrCh }()
				ready <- nil
				for _, line := range buffered {
					lines <- line
				}
				for line := range innerLines {
					lines <- line
				}
				return
			}

			// No content and innerLines closed → the process has exited, so
			// the stderr verdict is available. Only an actually-missing session
			// justifies the --session-id retry: retrying against an existing
			// session re-runs the turn at best and produces a second empty
			// stream at worst.
			completion := <-sessErrCh
			if !completion.retryable() {
				if sawResult {
					log.Printf("Resume run ended with a result and no content (session exists); forwarding %d buffered event(s) instead of retrying", len(buffered))
					ready <- nil
					for _, line := range buffered {
						lines <- line
					}
					return
				}
				if completion.Err != nil {
					ready <- fmt.Errorf("%w%s", completion.Err, lastOutputNote(buffered))
				} else {
					ready <- fmt.Errorf("claude exited without a usable event%s (session exists; crash or first-line watchdog kill, check relay logs)", lastOutputNote(buffered))
				}
				return
			}

			attempts++
			retryArgs, fallback, ok := nextAttempt(args, completion)
			if !ok || attempts >= maxRunAttempts {
				ready <- fmt.Errorf("claude could not resume or fork session %s%s", sessionArg(args), lastOutputNote(buffered))
				return
			}
			retryPrompt := prompt
			if fallback {
				retryPrompt = withResumeFallback(prompt, resumeFallback(sessionArg(retryArgs)))
			}
			p, innerLines, sessErrCh, err = launchClaude(retryArgs, retryPrompt, workingDir, envVars, watchdogTimeout, keepStdin)
			if err != nil {
				ready <- err
				return
			}
			cmd = p.cmd
			if !handle.publish(p) {
				proc.KillGroup(cmd)
				go func() { <-sessErrCh }()
				for range innerLines {
				}
				ready <- fmt.Errorf("request cancelled during claude resume retry")
				return
			}
			args = retryArgs
			if hasArg(args, "--resume") {
				continue
			}
			go func() { <-sessErrCh }()

			firstLine, ok := <-innerLines
			if !ok {
				// The retry also died silently. Surfacing the failure beats the
				// old behavior (ready<-nil + empty 200 stream).
				ready <- fmt.Errorf("claude --session-id retry exited without producing any output")
				return
			}
			ready <- nil
			lines <- firstLine
			for line := range innerLines {
				lines <- line
			}
			return
		}

		firstLine, ok := <-innerLines
		if !ok {
			completion := <-sessErrCh
			if completion.Err != nil {
				ready <- completion.Err
			} else {
				ready <- fmt.Errorf("claude exited without producing any output (crash or first-line watchdog kill, check relay logs)")
			}
			return
		}
		go func() { <-sessErrCh }()
		ready <- nil
		lines <- firstLine
		for line := range innerLines {
			lines <- line
		}
	}()

	return lines, ready, handle
}

// runClaude is the non-streaming counterpart: collects all events, the final
// result text, and usage. Auto-retries with --session-id if --resume yields
// no content.
func runClaude(args []string, prompt, workingDir string, envVars map[string]string) (events []claudeEvent, lastText, result string, usage *openai.UsageInfo, rawUsage *claudeUsage, costUSD float64, err error) {
	return runClaudeAttempt(args, prompt, workingDir, envVars, 0)
}

func runClaudeAttempt(args []string, prompt, workingDir string, envVars map[string]string, attempt int) (events []claudeEvent, lastText, result string, usage *openai.UsageInfo, rawUsage *claudeUsage, costUSD float64, err error) {
	_, lines, sessErrCh, err := launchClaude(args, prompt, workingDir, envVars, firstLineTimeout, false)
	if err != nil {
		return
	}

	for line := range lines {
		if line == "" {
			continue
		}
		if openai.DebugLogging() && !openai.PersonalPrivate(envVars) {
			log.Printf("[CLAUDE RAW] %s", line)
		}
		var event claudeEvent
		if jsonErr := json.Unmarshal([]byte(line), &event); jsonErr != nil {
			log.Printf("Failed to parse claude event: %v", jsonErr)
			continue
		}
		rateLimits.observe(event.RateLimitInfo)
		noteTurnEvent(sessionArg(args), &event)
		events = append(events, event)

		text := extractTextFromEvent(&event)
		if text != "" {
			lastText = text
		}
		if event.Type == "result" {
			meterResult(sessionArg(args), &event)
			if event.Result != "" {
				result = event.Result
			}
			if eu := effectiveUsage(&event); eu != nil {
				usage = openai.BuildUsageInfo(eu.InputTokens, eu.OutputTokens, eu.CacheReadInputTokens, eu.CacheCreationInputTokens)
				rawUsage = eu
				costUSD = event.TotalCostUSD
			}
		}
	}

	// Retry with --session-id only when the session is actually missing (stderr
	// marker) — a blind retry on any empty output re-runs the turn against an
	// existing session and hides the original failure.
	completion := <-sessErrCh
	if hasArg(args, "--resume") && lastText == "" && result == "" && attempt+1 < maxRunAttempts {
		if retryArgs, fallback, ok := nextAttempt(args, completion); ok {
			if fallback {
				prompt = withResumeFallback(prompt, resumeFallback(sessionArg(retryArgs)))
			}
			return runClaudeAttempt(retryArgs, prompt, workingDir, envVars, attempt+1)
		}
	}
	// Preserve structured API errors/content already returned by the CLI.
	// Only an otherwise empty response needs the safe process diagnostic.
	if lastText == "" && result == "" {
		err = completion.Err
	}
	return
}
