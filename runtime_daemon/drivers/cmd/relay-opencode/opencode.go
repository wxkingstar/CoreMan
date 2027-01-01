package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/attachments"
	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// seatHomeEnv names the seat directory the node agent picked for opencode; the
// seat's key is in its opencode/auth.json. opencode 1.x reads credentials from
// $XDG_DATA_HOME/opencode/auth.json, but setting XDG_DATA_HOME for the whole
// node would move every other tool's data too, so only the opencode child sees
// the seat as XDG_DATA_HOME, with sessions kept in the default database
// (OPENCODE_DB) so a seat switch keeps every conversation resumable. opencode
// 2.x keeps credentials in that database instead and would copy the seat's
// auth.json into it, so there the seat's key is made the database's active
// credential (seatcred.go) and the child keeps the default data directory.
const seatHomeEnv = "OPENCODE_SEAT_HOME"

// defaultDataDir is opencode's own data directory without a seat.
func defaultDataDir() string {
	if dir := os.Getenv("XDG_DATA_HOME"); dir != "" {
		return filepath.Join(dir, "opencode")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "share", "opencode")
}

// resolveUploadDir stages attachments inside the working directory, under a
// git-ignored .relay_uploads/<session>, so the bot's file tools can read them.
func resolveUploadDir(workingDir, sessionsAbsDir, sessionID string) string {
	if sessionID == "" {
		return ""
	}
	if workingDir != "" {
		return filepath.Join(workingDir, ".relay_uploads", sessionID)
	}
	return filepath.Join(sessionsAbsDir, sessionID, "files")
}

// cleanEnv builds the child environment: the driver's own minus task
// credentials left over from elsewhere, plus this turn's variables. Personal
// tools credentials reach only a turn that mounts their server.
func cleanEnv(extra map[string]string) []string {
	var env []string
	hasFilewatcherSetting := false
	for _, e := range os.Environ() {
		if strings.HasPrefix(e, "COREMAN_CA_FILE=") || strings.HasPrefix(e, "COREMAN_COLLABORATION_") || strings.HasPrefix(e, "COREMAN_BOT_HELP_") || strings.HasPrefix(e, "COREMAN_FEISHU_PERSONAL_") || strings.HasPrefix(e, "COREMAN_FEISHU_DOCS_") || strings.HasPrefix(e, "COREMAN_WECOM_PERSONAL_") || strings.HasPrefix(e, "COREMAN_SYSTEMS_MCP_") || strings.HasPrefix(e, "COREMAN_SYSTEM_MCP") || strings.HasPrefix(e, "COREMAN_EXT_API_KEY=") || strings.HasPrefix(e, "OPENCODE_CONFIG_CONTENT=") || strings.HasPrefix(e, "OPENCODE_PERMISSION=") || strings.HasPrefix(e, seatHomeEnv+"=") {
			continue
		}
		if strings.HasPrefix(e, "OPENCODE_DISABLE_FILEWATCHER=") || strings.HasPrefix(e, "OPENCODE_FILEWATCHER_DISABLE=") {
			hasFilewatcherSetting = true
		}
		env = append(env, e)
	}
	if seat := os.Getenv(seatHomeEnv); seat != "" && !v2() {
		env = append(env, "XDG_DATA_HOME="+seat, "OPENCODE_DB="+filepath.Join(defaultDataDir(), "opencode.db"))
	}
	env = append(env, "OPENCODE_DISABLE_AUTOUPDATE=1")
	if !hasFilewatcherSetting {
		env = append(env, "OPENCODE_DISABLE_FILEWATCHER=1")
	}
	feishu := openai.FeishuPersonalEnabled(extra)
	wecom := openai.WecomPersonalEnabled(extra)
	docs := openai.FeishuDocsEnabled(extra)
	for k, v := range extra {
		if k == "COREMAN_EXT_API_KEY" || k == "COREMAN_CA_FILE" {
			continue // only the per-turn provider proxy / driver env owns these
		}
		if (strings.HasPrefix(k, "COREMAN_FEISHU_PERSONAL_") && !feishu) || (strings.HasPrefix(k, "COREMAN_WECOM_PERSONAL_") && !wecom) || (strings.HasPrefix(k, "COREMAN_FEISHU_DOCS_") && !docs) {
			continue
		}
		if strings.HasPrefix(k, "OPENCODE_") || k == "XDG_DATA_HOME" {
			continue // the bot cannot redirect opencode's own configuration
		}
		env = append(env, k+"="+v)
	}
	return env
}

// setDir runs cmd in dir. 2.x takes its project directory from $PWD rather
// than the process's working directory (verified on 2.4.0: a run started with
// only the working directory set worked in the driver's own directory), so
// PWD is set to match.
func setDir(cmd *exec.Cmd, dir string) {
	if dir == "" {
		return
	}
	cmd.Dir = dir
	env := cmd.Env[:0:0]
	for _, e := range cmd.Env {
		if !strings.HasPrefix(e, "PWD=") {
			env = append(env, e)
		}
	}
	cmd.Env = append(env, "PWD="+dir)
}

// carriedFile is a session exported on another node (runtime switch) and
// copied next to its binding; it is imported before the session is resumed.
const carriedFile = "opencode_import.json"

// importCarried imports a carried session once. Verified: `opencode import`
// keeps the session ID; 1.x merges into an existing session without losing
// messages. 2.x (`opencode session import`) skips a session it already has
// ("Session already exists"), which would keep this node's older copy, so the
// local copy of the bound session is deleted and the carried one imported in
// its place. The carried copy is the newer one: it was exported where the
// conversation last ran. A failed import never costs more than the
// conversation's local copy; the file is removed either way and a missing
// session falls back as usual.
func importCarried(sessionDir, workingDir, bound string) {
	path := filepath.Join(sessionDir, carriedFile)
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return
	}
	defer os.Remove(path)
	if !v2() {
		runCLI(workingDir, 2*time.Minute, "import", path)
		return
	}
	out, ok := runCLI(workingDir, 2*time.Minute, "session", "import", path, "--standalone")
	if !ok || !strings.Contains(out, "already exists") || bound == "" || exportedSessionID(path) != bound {
		return
	}
	if _, ok := runCLI(workingDir, time.Minute, "session", "delete", bound, "--standalone"); !ok {
		return
	}
	runCLI(workingDir, 2*time.Minute, "session", "import", path, "--standalone")
}

// cliOutputBytes bounds what runCLI keeps; `auth list --format json` must fit.
const cliOutputBytes = 256 * 1024

// runCLI runs one opencode maintenance command and returns its combined
// output. ok is false when it could not run, failed or timed out.
func runCLI(workingDir string, timeout time.Duration, args ...string) (string, bool) {
	cmd := exec.Command("opencode", args...)
	proc.SetNewProcessGroup(cmd)
	cmd.Env = cleanEnv(nil)
	setDir(cmd, workingDir)
	out := tailBuffer{limit: cliOutputBytes}
	pipe, err := cmd.StdoutPipe()
	if err != nil {
		return "", false
	}
	cmd.Stderr = cmd.Stdout
	if err := proc.Start(cmd); err != nil {
		log.Printf("opencode %s could not start: %v", args[0], err)
		return "", false
	}
	done := make(chan error, 1)
	go func() {
		s := bufio.NewScanner(pipe)
		s.Buffer(make([]byte, 0, 64*1024), cliOutputBytes)
		for s.Scan() {
			out.add(s.Text())
		}
		io.Copy(io.Discard, pipe) //nolint:errcheck // drain after an overlong line
		done <- proc.Wait(cmd)
	}()
	select {
	case err := <-done:
		if err != nil {
			log.Printf("opencode %s failed: %v", strings.Join(args[:min(2, len(args))], " "), err)
			return out.String(), false
		}
		return out.String(), true
	case <-time.After(timeout):
		proc.KillGroup(cmd)
		<-done
		log.Printf("opencode %s timed out", strings.Join(args[:min(2, len(args))], " "))
		return "", false
	}
}

// exportedSessionID reads info.id from an export ({"info": {...}, "messages":
// [...]}) without decoding the messages; "" when it is not where expected.
func exportedSessionID(path string) string {
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	dec := json.NewDecoder(bufio.NewReader(f))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return ""
	}
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return ""
		}
		if key != "info" {
			return "" // info comes first in opencode's exports
		}
		var info struct {
			ID string `json:"id"`
		}
		if err := dec.Decode(&info); err != nil {
			return ""
		}
		return info.ID
	}
	return ""
}

// opencodeInput is one resolved `opencode run` invocation.
type opencodeInput struct {
	Args     []string          // CLI args after `opencode`
	Stdin    string            // prompt text
	IsResume bool              // true = continuing an opencode session
	Session  string            // the opencode session being continued
	Files    []string          // attachments passed with -f
	Env      map[string]string // OPENCODE_CONFIG_CONTENT and project MCP literals
	// Carried is set on a fresh input whose request brought a text
	// continuation (no session bound, or a rebuilt one): the earlier context
	// reaches the new session, so the answer must not claim the conversation
	// record is gone.
	Carried bool
	// Gone marks a resume whose session is known to be missing (2.x, see
	// sessionGone): the handlers rebuild it before launching.
	Gone bool
	// Variant is the reasoning effort carried in the model argument (2.x);
	// withoutVariant drops it when the model has no such variant.
	Variant string
	// SessionID is the client session whose turn this is, and Uploads where
	// its attachments are written: messages may be added while it runs (2.x,
	// see serve.go).
	SessionID, Uploads string
	// MaxContextTokens is the caller's context limit, 0 when unset. On 2.x a
	// resumed session at or above it is compacted on its private server before
	// the prompt runs (see compaction.go).
	MaxContextTokens int
	// CompactProvider is the turn's external provider without the waiting
	// request's runtime loopback route. A detached compaction registers a route
	// of its own from it so it outlives the waiting HTTP request (compaction.go).
	CompactProvider *openai.ProviderConfig
	// SystemFile, PermissionMode, AddDirs and EnvVars let a detached compaction
	// rebuild the turn's OPENCODE_CONFIG_CONTENT with its own provider route.
	SystemFile     string
	PermissionMode string
	AddDirs        []string
	EnvVars        map[string]string
}

// buildInput converts the request into an `opencode run` invocation. With a
// bound opencode session only the latest user message is sent; opencode keeps
// the rest. The platform rules go through the instructions file each turn, so
// a resumed session always runs on the current rules. 2.x runs a private
// server (--standalone) and auto-approves what the permission policy does not
// deny (--auto); its failures arrive as events, so no logs are read.
func buildInput(req *openai.ChatCompletionRequest, model, session, uploadDir, systemFile string) opencodeInput {
	out := opencodeInput{
		SessionID:        req.SessionID,
		Uploads:          uploadDir,
		MaxContextTokens: maxContextTokensOf(req),
		CompactProvider:  cloneProviderConfig(req.ProviderConfig),
		SystemFile:       systemFile,
		PermissionMode:   req.PermissionMode,
		AddDirs:          append([]string(nil), req.AddDirs...),
		EnvVars:          req.EnvVars,
	}
	modern := v2()
	if modern {
		out.Args = []string{"run", "--standalone", "--format", "json", "--auto"}
	} else {
		out.Args = []string{"run", "--format", "json", "--print-logs", "--log-level", "WARN"}
	}
	if session != "" {
		out.IsResume = true
		out.Session = session
		out.Args = append(out.Args, "--session", session)
	}
	bare := cliModel(model)
	providerTurn := false
	if providerModel := opencodeProviderModel(req.ProviderConfig); providerModel != "" {
		bare = providerModel
		providerTurn = true
	}
	switch {
	case modern && bare != "" && req.Effort != "" && !providerTurn:
		out.Variant = req.Effort
		out.Args = append(out.Args, "--model", bare+"#"+req.Effort)
	case bare != "":
		out.Args = append(out.Args, "--model", bare)
	}
	if !modern && req.Effort != "" && !providerTurn {
		out.Args = append(out.Args, "--variant", req.Effort)
	}

	if session != "" {
		out.Stdin, out.Files = lastUserMessage(req.Messages, uploadDir)
	} else {
		out.Stdin, out.Files = flattenForFreshSession(req.Messages, uploadDir)
	}
	// -f takes the rest of the arguments, so the prompt goes through stdin.
	for _, f := range out.Files {
		out.Args = append(out.Args, "--file", f)
	}

	config, literals := buildTurnConfig(req, systemFile)
	out.Env = map[string]string{"OPENCODE_CONFIG_CONTENT": config}
	for k, v := range literals {
		out.Env[k] = v
	}
	if req.ProviderConfig != nil && req.ProviderConfig.ProxyNonce != "" {
		out.Env["COREMAN_EXT_API_KEY"] = req.ProviderConfig.ProxyNonce
	}
	return out
}

// withoutVariant is the same run on the model's default variant.
func (in opencodeInput) withoutVariant() opencodeInput {
	if in.Variant == "" {
		return in
	}
	args := append([]string(nil), in.Args...)
	for i := 0; i+1 < len(args); i++ {
		if args[i] == "--model" {
			args[i+1] = strings.TrimSuffix(args[i+1], "#"+in.Variant)
			break
		}
	}
	in.Args, in.Variant = args, ""
	return in
}

// variantRejected reports a run that failed before doing anything because the
// model has no such variant, verified on 2.4.0 as the first and only event:
//
//	{"type":"error","error":{"type":"provider.no-route","message":"Variant unavailable for opencode-go/glm-5.3-flash: nonsense"}}
func variantRejected(input opencodeInput, ev opencodeEvent) bool {
	return input.Variant != "" && ev.Type == "error" && ev.Error != nil &&
		strings.HasPrefix(ev.Error.Message, "Variant unavailable")
}

// cliModel turns CoreMan's `opencode/<provider>/<model>` into opencode's
// `<provider>/<model>`. A bare model name is taken from the OpenCode Go plan.
func cliModel(model string) string {
	bare := strings.TrimPrefix(model, "opencode/")
	if bare == "" {
		return ""
	}
	if !strings.Contains(bare, "/") {
		return "opencode-go/" + bare
	}
	return bare
}

// writeSystemFile stores this turn's platform rules where the instructions
// layer points. Returns "" when there are none.
func writeSystemFile(messages []openai.ChatMessage, dir string) (string, error) {
	rules := joinSystemMessages(messages)
	if rules == "" || dir == "" {
		return "", nil
	}
	if err := os.MkdirAll(dir, 0700); err != nil {
		return "", err
	}
	path := filepath.Join(dir, "coreman_rules.md")
	tmp, err := os.CreateTemp(dir, ".rules-*")
	if err != nil {
		return "", err
	}
	defer os.Remove(tmp.Name())
	if _, err = tmp.WriteString(rules); err == nil {
		err = tmp.Close()
	} else {
		tmp.Close()
	}
	if err != nil {
		return "", err
	}
	return path, os.Rename(tmp.Name(), path)
}

// joinSystemMessages concatenates every system message, separated by blank lines.
func joinSystemMessages(messages []openai.ChatMessage) string {
	var parts []string
	for _, msg := range messages {
		if msg.Role != "system" {
			continue
		}
		if sp := msg.ContentString(); sp != "" {
			parts = append(parts, sp)
		}
	}
	return strings.Join(parts, "\n\n")
}

// lastUserMessage extracts the latest user message and its attachments.
func lastUserMessage(messages []openai.ChatMessage, uploadDir string) (text string, files []string) {
	for i := len(messages) - 1; i >= 0; i-- {
		if messages[i].Role != "user" {
			continue
		}
		text = messages[i].ContentString()
		saved, lost := attachments.ExtractAndSave(messages[i].Content, uploadDir, "opencode-img", "opencode-file")
		for _, f := range saved {
			files = append(files, f.Path)
		}
		if lost != "" {
			text += "\n" + lost
		}
		return
	}
	return
}

// flattenForFreshSession turns the whole history into the first prompt of a new
// opencode session. System messages go through the instructions file instead.
func flattenForFreshSession(messages []openai.ChatMessage, uploadDir string) (prompt string, files []string) {
	var parts []string
	for _, msg := range messages {
		switch msg.Role {
		case "system":
			continue
		case "user":
			saved, lost := attachments.ExtractAndSave(msg.Content, uploadDir, "opencode-img", "opencode-file")
			for _, f := range saved {
				files = append(files, f.Path)
			}
			text := "User: " + msg.ContentString()
			if lost != "" {
				text += "\n" + lost
			}
			parts = append(parts, text)
		case "assistant":
			parts = append(parts, "Assistant: "+msg.ContentString())
		case "tool":
			name := msg.Name
			if name == "" {
				name = "tool"
			}
			parts = append(parts, fmt.Sprintf("Tool result for %s (call_id: %s):\n%s", name, msg.ToolCallID, msg.ContentString()))
		default:
			parts = append(parts, fmt.Sprintf("%s: %s", msg.Role, msg.ContentString()))
		}
	}
	return strings.Join(parts, "\n\n"), files
}

// turnInput is the first input for a turn and whether it is a fork. A bound
// session is resumed. With no binding, a fork of another session comes first;
// otherwise the turn starts a fresh session, with the platform's text
// continuation when the request brings one: the platform sends it only for a
// session it believes was carried over natively, so no binding here means that
// state did not arrive.
func turnInput(req *openai.ChatCompletionRequest, model, bound, uploadDir, systemFile string) (opencodeInput, bool) {
	input := buildInput(req, model, bound, uploadDir, systemFile)
	if bound != "" {
		return input, false
	}
	if forked, ok := forkedInput(req, model, uploadDir, systemFile); ok {
		return forked, true
	}
	if req.ResumeFallback != "" {
		input.Stdin = withResumeFallback(input.Stdin, req.ResumeFallback)
		input.Carried = true
	}
	return input, false
}

// newRebuildFresh builds the retry used when the bound opencode session no
// longer exists: the binding is dropped and the turn starts a new session with
// the full history plus the platform's continuation note.
func newRebuildFresh(sessions *sessionMap, req *openai.ChatCompletionRequest, model, uploadDir, systemFile string) func() opencodeInput {
	return func() opencodeInput {
		sessions.Forget(req.SessionID)
		input := buildInput(req, model, "", uploadDir, systemFile)
		input.Stdin = withResumeFallback(input.Stdin, req.ResumeFallback)
		input.Carried = req.ResumeFallback != ""
		return input
	}
}

// stderrTailBytes bounds how much trailing stderr a launch keeps.
const stderrTailBytes = 8 * 1024

type tailBuffer struct {
	mu    sync.Mutex
	limit int
	buf   []byte
}

func (t *tailBuffer) add(line string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.buf = append(t.buf, line...)
	t.buf = append(t.buf, '\n')
	if over := len(t.buf) - t.limit; over > 0 {
		t.buf = append(t.buf[:0:0], t.buf[over:]...)
	}
}

func (t *tailBuffer) Write(p []byte) (int, error) {
	t.add(strings.TrimSuffix(string(p), "\n"))
	return len(p), nil
}

func (t *tailBuffer) String() string {
	t.mu.Lock()
	defer t.mu.Unlock()
	return string(t.buf)
}

// streamErrorLine matches opencode's own log line for a failed model call:
//
//	level=ERROR … message="stream error" … error.error="AI_APICallError: Free usage limit reached. …"
//
// Verified: on such a failure `opencode run --format json` prints no JSON
// event and does not exit, so this log line is the only signal.
var streamErrorLine = regexp.MustCompile(`level=ERROR .*message="stream error".*error\.error="((?:[^"\\]|\\.)*)"`)

// apiErrorPrefix strips the SDK class name from a model call error.
var apiErrorPrefix = regexp.MustCompile(`^AI_[A-Za-z]+Error:\s*`)

func parseStreamError(line string) string {
	m := streamErrorLine.FindStringSubmatch(line)
	if m == nil {
		return ""
	}
	msg := strings.ReplaceAll(m[1], `\"`, `"`)
	return strings.TrimSpace(apiErrorPrefix.ReplaceAllString(msg, ""))
}

// launched is one running `opencode run`.
type launched struct {
	cmd        *exec.Cmd
	interrupt  func() // asks the run to stop; does not block
	lines      <-chan string
	apiErrors  <-chan string
	waitErr    func() error
	stderrTail func() string
}

// launchOption carries the request context and the stream callbacks
// compaction uses to announce itself and keep the stream alive while waiting.
type launchOption func(*launchConfig)

type launchConfig struct {
	ctx       context.Context
	notice    func()
	keepalive func()
}

func withCompaction(ctx context.Context, notice, keepalive func()) launchOption {
	return func(c *launchConfig) {
		c.ctx, c.notice, c.keepalive = ctx, notice, keepalive
	}
}

// launchOpencode starts `opencode run`. lines carries stdout JSON events and
// closes after the process is reaped; apiErrors carries model call failures
// read from opencode's log on stderr. On 2.x the turn of a session runs on a
// server of its own that also takes messages for it, see serve.go.
func launchOpencode(input opencodeInput, workingDir string, envExtra map[string]string, opts ...launchOption) (run *launched, err error) {
	cfg := launchConfig{ctx: context.Background()}
	for _, opt := range opts {
		opt(&cfg)
	}
	env := cleanEnv(envExtra)
	for key, value := range input.Env {
		env = append(env, key+"="+value)
	}
	args := input.Args
	var srv *server
	if v2() && input.SessionID != "" {
		if job := ensureCompaction(input, workingDir, env); job != nil {
			if cfg.notice != nil {
				cfg.notice()
			}
			if !awaitCompaction(cfg.ctx, job, cfg.keepalive) {
				return nil, cfg.ctx.Err()
			}
		}
		if srv, err = startServer(input.SessionID, input.Uploads, workingDir, env); err != nil {
			return nil, err
		}
		defer func() {
			if err != nil {
				srv.end()
				srv.close()
			}
		}()
		env = append(env, "OPENCODE_PASSWORD="+srv.password)
		args = append([]string(nil), args...)
		for i, arg := range args {
			if arg == "--standalone" {
				args = append(args[:i], append([]string{"--server", srv.url}, args[i+1:]...)...)
				break
			}
		}
	}
	cmd := exec.Command("opencode", args...)
	proc.SetNewProcessGroup(cmd)
	cmd.Env = env
	interrupt := func() { proc.InterruptGroup(cmd) }
	if srv != nil {
		interrupt = func() {
			go func() {
				srv.end()
				proc.InterruptGroup(cmd)
			}()
		}
	}
	setDir(cmd, workingDir)
	cmd.Stdin = strings.NewReader(input.Stdin)

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		return nil, fmt.Errorf("failed to create stdout pipe: %v", err)
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		return nil, fmt.Errorf("failed to create stderr pipe: %v", err)
	}
	if err := proc.StartWith(cmd, interrupt); err != nil {
		return nil, fmt.Errorf("failed to start opencode: %v", err)
	}

	apiErrors := make(chan string, 4)
	stderr := &tailBuffer{limit: stderrTailBytes}
	var stderrDone sync.WaitGroup
	stderrDone.Add(1)
	go func() {
		defer stderrDone.Done()
		s := bufio.NewScanner(stderrPipe)
		s.Buffer(make([]byte, 0, 64*1024), 1024*1024)
		private := openai.PersonalPrivate(envExtra)
		for s.Scan() {
			line := openai.RedactCollaborationToken(s.Text(), envExtra)
			stderr.add(line)
			if msg := parseStreamError(line); msg != "" {
				select {
				case apiErrors <- msg:
				default:
				}
			}
			if private {
				line = openai.PrivateContentPreview(line, 0, true)
			}
			log.Printf("opencode stderr: %s", line)
		}
		if err := s.Err(); err != nil {
			log.Printf("opencode stderr scanner error: %v", err)
			io.Copy(io.Discard, stderrPipe) //nolint:errcheck // backstop drain
		}
	}()

	lines := make(chan string, 128)
	waitDone := make(chan struct{})
	var waitErrVal error
	go func() {
		defer close(lines)
		outputErr := proc.ReadLines(stdoutPipe, interrupt, func() { proc.KillGroup(cmd) }, func(line []byte) {
			if srv != nil {
				srv.forward(string(line), lines)
			} else {
				lines <- string(line)
			}
		})
		stderrDone.Wait()
		err := proc.Wait(cmd)
		if outputErr != nil {
			err = fmt.Errorf("opencode was stopped: %w", outputErr)
		}
		if err != nil {
			log.Printf("opencode command error: %v", err)
		}
		if srv != nil {
			srv.end()
			srv.close()
		}
		waitErrVal = err
		close(waitDone)
	}()

	return &launched{
		cmd:       cmd,
		interrupt: interrupt,
		lines:     lines,
		apiErrors: apiErrors,
		waitErr: func() error {
			<-waitDone
			return waitErrVal
		},
		stderrTail: func() string {
			<-waitDone
			return stderr.String()
		},
	}, nil
}
