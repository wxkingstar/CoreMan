// Command relay-claude is the OpenAI-compatible HTTP front-end that drives
// the `claude` CLI. It accepts /v1/chat/completions requests, spawns
// `claude --output-format stream-json` per request, and translates Claude's
// stream events back into OpenAI SSE.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
	"clawrelay-api/pkg/sessions"
)

var version = "2.3.1"

// buildCommit is stamped at build time via:
//
//	go build -ldflags "-X main.buildCommit=$(git rev-parse --short HEAD)"
//
// so /health can tell exactly which source built a running binary (the
// 1.1.6-not-in-repo incident made version numbers alone untrustworthy).
var buildCommit = "unknown"

var defaultModel = "claude-opus-5-6"

// availableModels is what /v1/models returns. Extend as needed; the relay
// passes any unknown model through to claude (so adding here is purely
// cosmetic / discovery for clients). IDs are native Claude Code model names;
// resolveModel still strips any "provider/" prefix a client sends.
var availableModels = []openai.ModelInfo{
	{ID: "claude-fable-5-1", Object: "model", Created: 1700000000, OwnedBy: "anthropic"},
	{ID: "claude-opus-5-6", Object: "model", Created: 1700000000, OwnedBy: "anthropic"},
	{ID: "claude-sonnet-5-6", Object: "model", Created: 1700000000, OwnedBy: "anthropic"},
	{ID: "claude-haiku-5-5", Object: "model", Created: 1700000000, OwnedBy: "anthropic"},
}

var modelAliases = map[string]string{
	"gpt-4":         "opus",
	"gpt-4o":        "sonnet",
	"gpt-4-turbo":   "sonnet",
	"gpt-3.5-turbo": "haiku",
	"gpt-4o-mini":   "haiku",
}

var allowedOrigins = []string{}

// Process-wide singletons. Created in main() and read from handlers.
var (
	sessionStore *sessions.Store
	stats        = openai.NewStats()

	relayMode = "v1"
)

func resolveModel(model string) string {
	if idx := strings.LastIndex(model, "/"); idx >= 0 {
		model = model[idx+1:]
	}
	if alias, ok := modelAliases[model]; ok {
		return alias
	}
	return model
}

func chatCompletionsHandler(w http.ResponseWriter, r *http.Request) {
	openai.SetCORSHeaders(w, r, allowedOrigins)
	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusOK)
		return
	}
	if r.Method != http.MethodPost {
		openai.WriteError(w, http.StatusMethodNotAllowed, "method_not_allowed", "Only POST is accepted")
		return
	}

	// Cap the body before ReadAll: without a limit a single oversized (or
	// malicious) request would be buffered whole into memory. 64 MiB leaves
	// ample headroom for base64-embedded attachments.
	r.Body = http.MaxBytesReader(w, r.Body, 64<<20)
	bodyBytes, err := io.ReadAll(r.Body)
	if err != nil {
		var maxErr *http.MaxBytesError
		if errors.As(err, &maxErr) {
			openai.WriteError(w, http.StatusRequestEntityTooLarge, "invalid_request_error",
				fmt.Sprintf("Request body exceeds the %d byte limit", maxErr.Limit))
			return
		}
		openai.WriteError(w, http.StatusBadRequest, "invalid_request_error", fmt.Sprintf("Failed to read body: %v", err))
		return
	}
	// Bodies carry chat messages and prompts: size only unless RELAY_DEBUG=1.
	openai.LogRequestBody(bodyBytes)

	var req openai.ChatCompletionRequest
	if err := json.Unmarshal(bodyBytes, &req); err != nil {
		openai.WriteError(w, http.StatusBadRequest, "invalid_request_error", fmt.Sprintf("Invalid JSON: %v", err))
		return
	}
	if len(req.Messages) == 0 {
		openai.WriteError(w, http.StatusBadRequest, "invalid_request_error", "messages array is required and must not be empty")
		return
	}

	release, err := proc.AcquireSession(r.Context(), req.SessionID)
	if err != nil {
		return
	}
	defer release()

	// A session in its background phase answers in its live process (see
	// live.go); one that is ending is waited out, so a session never has
	// two processes.
	if s := lookupLive(req.SessionID); s != nil {
		if joinLive(w, r, s, &req) {
			return
		}
		if !req.LiveJoin {
			waitLiveEnded(s)
			dropLive(s)
		}
	}
	if req.LiveJoin {
		// The platform sent no credentials for a joined turn: never start a
		// process from it. It rebuilds the turn and resends without live_join.
		writeLiveError(w, http.StatusConflict, "not_live", "the session is not in its background phase")
		return
	}
	if req.SessionID != "" && req.ResumeFallback != "" {
		resumeFallbacks.Store(req.SessionID, req.ResumeFallback)
		defer resumeFallbacks.Delete(req.SessionID)
	}
	if req.SessionID != "" && req.ForkSessionID != "" {
		forkSources.Store(req.SessionID, req.ForkSessionID)
		defer forkSources.Delete(req.SessionID)
	}

	providerCleanup := func() {}
	if req.ProviderConfig != nil {
		cleanup, err := setupClaudeProvider(&req)
		if err != nil {
			openai.WriteError(w, http.StatusBadRequest, "invalid_request_error", err.Error())
			return
		}
		providerCleanup = cleanup
	}
	cleanupBox := newCleanupBox(providerCleanup)
	defer cleanupBox.run()

	model := resolveModel(req.Model)
	if req.ProviderConfig != nil && req.ProviderConfig.ModelID != "" {
		model = req.ProviderConfig.ModelID
	}
	if model == "" {
		model = defaultModel
	}

	includeUsage := req.StreamOptions != nil && req.StreamOptions.IncludeUsage
	hasTools := len(req.Tools) > 0

	var sessionDir string
	if req.SessionID != "" {
		sessionDir = filepath.Join(sessionStore.AbsDir(), req.SessionID, "files")
	}
	prompt, systemPrompt, tempFiles := buildPromptFromMessages(req.Messages, sessionDir)
	if len(tempFiles) > 0 {
		defer func() {
			for _, f := range tempFiles {
				os.Remove(f)
			}
		}()
	}

	if hasTools {
		systemPrompt += buildToolPrompt(req.Tools)
		log.Printf("Injected %d tool definitions into system prompt", len(req.Tools))
	}

	chatID := openai.GenerateChatID()
	created := time.Now().Unix()

	log.Printf("ChatCompletion request: model=%s stream=%v messages=%d tools=%d",
		model, req.Stream, len(req.Messages), len(req.Tools))

	args, stdinData := buildClaudeArgs(&req, model, prompt, systemPrompt)
	startTurn(req.SessionID)
	args = forkTurnArgs(args)

	if openai.DebugLogging() {
		log.Printf("Claude args: %v (stdin length: %d bytes)", openai.RedactArgs(args), len(stdinData))
	} else {
		log.Printf("Claude invocation: model=%s args=%d stdin=%d bytes", model, len(args), len(stdinData))
	}

	workingDir := req.WorkingDir
	envVars := req.EnvVars
	if req.ProviderConfig != nil {
		envVars = claudeProviderEnv(envVars, req.ProviderConfig)
	}
	sessionID := req.SessionID
	sessionStore.LogRequest(sessionID, &req)

	// A background phase needs a session to come back to and a platform that
	// set its deadline. The other turns of a session only stay open to
	// messages while they run.
	var live *liveStart
	if req.Stream && !hasTools && sessionID != "" {
		live = &liveStart{cleanup: cleanupBox}
	}
	if live != nil && req.LiveDeadline > 0 {
		live = &liveStart{owner: req.LiveOwner, deadline: req.LiveDeadline, private: openai.PersonalPrivate(envVars), cleanup: cleanupBox}
		withCeiling := make(map[string]string, len(envVars)+1)
		for k, v := range envVars {
			withCeiling[k] = v
		}
		withCeiling["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = liveCeilingEnv(req.LiveDeadline, time.Now())
		envVars = withCeiling
	}

	if req.Stream {
		if hasTools {
			handleBufferedStreamResponse(w, r, args, stdinData, chatID, created, model, includeUsage, workingDir, envVars, sessionID)
		} else {
			handleStreamResponseLive(w, r, args, stdinData, chatID, created, model, includeUsage, workingDir, envVars, sessionID, live)
		}
	} else {
		handleNonStreamResponse(w, r, args, stdinData, chatID, created, model, hasTools, workingDir, envVars, sessionID)
	}
}

func modelsHandler(w http.ResponseWriter, r *http.Request) {
	openai.SetCORSHeaders(w, r, allowedOrigins)
	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusOK)
		return
	}
	resp := openai.ModelListResponse{Object: "list", Data: availableModels}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(resp)
}

func healthHandler(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "claude", "--version")
	if err := cmd.Run(); err != nil {
		http.Error(w, fmt.Sprintf("Claude CLI not available: %v", err), http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]any{
		// Background phase: /live/* and live_owner/live_deadline/live_join.
		"live_sessions": true,
		"live_count":    liveCount(),
		"status":        "healthy",
		"backend":       "claude",
		"version":       version,
		"commit":        buildCommit,
		"mode":          relayMode,
		"capabilities": map[string]bool{
			// Feishu personal tools mount on top of the bot's normal
			// capabilities. The retired feishu_personal_restricted_v1 is not
			// advertised, so servers that still expect the restricted mode
			// send no personal credentials here.
			"feishu_personal_tools_v1": true,
			// Feishu group chats can mount the group docs MCP (coreman_feishu_docs).
			"feishu_group_docs_v1": true,
			// Work task turns outside a group mount it too (COREMAN_FEISHU_DOCS_SCOPE=work).
			"feishu_work_docs_v1": true,
			// WeCom personal tools are an independent server that mounts the
			// same way.
			"wecom_personal_tools_v1": true,
			// Session history omits env vars, so the session owner may view it.
			"owner_session_view_v1": true,
			// POST /steer adds a message to the session's running turn.
			"turn_steer_v1":       true,
			"turn_steer_media_v1": true,
			// The business system catalog MCP (coreman_systems) can be mounted.
			"systems_catalog_v1": true,
			// Business systems served as MCP servers (system_<key>) can be mounted.
			"system_mcp_v1": true,
			// A resume_fallback note is used when --resume finds no session.
			"resume_fallback_v1": true,
			"session_fork_v1":    true,
			// Tool starts carry x_target (what the call acts on) for the
			// platform's tool trace.
			"tool_trace_v1": true,
			// Per-turn external provider_config via the loopback proxy.
			"custom_provider_v1": true,
		},
	})
}

func statsHandler(w http.ResponseWriter, r *http.Request) {
	openai.SetCORSHeaders(w, r, allowedOrigins)
	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusOK)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	// rate_limits is the latest subscription quota seen on any request; the
	// node agent reports it instead of running its own probe.
	json.NewEncoder(w).Encode(struct {
		openai.TokenStatsSnapshot
		RateLimits *rateLimitSnapshot `json:"rate_limits"`
	}{stats.Snapshot(), rateLimits.snapshot()})
}

func main() {
	parentPID := flag.Int("parent-pid", 0, "exit when the supervising daemon exits")
	socketPath := flag.String("socket", "", "private Unix socket (Daemon transport)")
	port := flag.String("port", "50009", "port to listen on")
	proxy := flag.String("proxy", "", "HTTP/HTTPS proxy URL (e.g. http://127.0.0.1:7890)")
	model := flag.String("model", "", "default model name (e.g. claude-opus-5-6)")
	sessionsDir := flag.String("sessions-dir", "sessions", "directory for session log files + attachments")
	logFilePath := flag.String("log-file", "relay-claude.log", "log file path (use - for stdout only)")
	showVersion := flag.Bool("version", false, "show version and exit")
	flag.Parse()

	if *showVersion {
		fmt.Println(version)
		os.Exit(0)
	}

	if *model != "" {
		defaultModel = *model
		log.Printf("Default model set to: %s", defaultModel)
	}

	if v := os.Getenv("RELAY_FIRST_LINE_TIMEOUT_SECS"); v != "" {
		if secs, err := strconv.Atoi(v); err == nil && secs > 0 {
			firstLineTimeout = time.Duration(secs) * time.Second
			log.Printf("first-line watchdog timeout set to %s (RELAY_FIRST_LINE_TIMEOUT_SECS)", firstLineTimeout)
		} else {
			log.Printf("ignoring invalid RELAY_FIRST_LINE_TIMEOUT_SECS=%q", v)
		}
	}

	if *proxy != "" {
		os.Setenv("HTTP_PROXY", *proxy)
		os.Setenv("HTTPS_PROXY", *proxy)
		os.Setenv("http_proxy", *proxy)
		os.Setenv("https_proxy", *proxy)
	}

	if *logFilePath != "-" {
		logFile, err := os.OpenFile(*logFilePath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0666)
		if err != nil {
			log.Fatalf("Failed to open log file: %v", err)
		}
		defer logFile.Close()
		log.SetOutput(io.MultiWriter(os.Stdout, logFile))
	}
	log.SetFlags(log.Ldate | log.Ltime | log.Lmicroseconds | log.Lshortfile)

	sessionStore = sessions.New(*sessionsDir)
	sessionStore.StartCleanup(72*time.Hour, 1*time.Hour)
	resumeMeter = newSessionMeter(sessionStore.AbsDir())
	turnPoints = newTurnPointTracker(sessionStore.AbsDir())

	mux := http.NewServeMux()
	mux.HandleFunc("/v1/chat/completions", chatCompletionsHandler)
	mux.HandleFunc("/v1/models", modelsHandler)
	mux.HandleFunc("/v1/stats", statsHandler)
	mux.HandleFunc("/health", healthHandler)
	mux.HandleFunc("/sessions", sessionStore.ListHandler())
	mux.HandleFunc("/session/", sessionStore.PageHandler())
	mux.HandleFunc("/live/attach", liveAttachHandler)
	mux.HandleFunc("/live/stop_task", liveStopTaskHandler)
	mux.HandleFunc("/live/close", liveCloseHandler)
	mux.HandleFunc("/live/list", liveListHandler)
	mux.HandleFunc("/steer", steerHandler)

	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.Header().Set("Access-Control-Allow-Methods", "*")
		w.Header().Set("Access-Control-Allow-Headers", "*")
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		log.Printf("HTTP %s %s from %s", r.Method, r.URL.Path, r.RemoteAddr)
		mux.ServeHTTP(w, r)
	})

	addr := "127.0.0.1:" + *port
	if *proxy != "" {
		log.Printf("Using proxy: %s", *proxy)
	}
	log.Printf("Starting relay-claude (Claude Code → OpenAI) on %s", addr)
	log.Printf("Endpoints:")
	log.Printf("  POST /v1/chat/completions")
	log.Printf("  GET  /v1/models")
	log.Printf("  GET  /v1/stats")
	log.Printf("  GET  /health")
	log.Printf("  GET  /sessions")
	log.Printf("  GET  /session/{id}")
	log.Printf("  POST /live/attach | /live/stop_task | /live/close, GET /live/list")

	var listener net.Listener
	var err error
	if *socketPath != "" {
		listener, err = net.Listen("unix", *socketPath)
		if err == nil {
			err = os.Chmod(*socketPath, 0600)
		}
	} else {
		listener, err = net.Listen("tcp", addr)
	}
	if err != nil {
		log.Fatal(err)
	}
	if err := proc.Serve(listener, handler, *parentPID); err != nil {
		log.Fatal(err)
	}
}
