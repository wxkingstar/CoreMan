package main

import (
	"fmt"
	"strconv"
	"strings"
	"sync"

	"clawrelay-api/pkg/extproxy"
	"clawrelay-api/pkg/openai"
)

// setupClaudeProvider registers this turn's loopback provider proxy when the
// request carries a provider_config. Claude only speaks the Anthropic wire
// protocol; an empty protocol defaults to it for convenience.
func setupClaudeProvider(req *openai.ChatCompletionRequest) (func(), error) {
	if req == nil || req.ProviderConfig == nil {
		return func() {}, nil
	}
	if strings.TrimSpace(req.ProviderConfig.Protocol) == "" {
		req.ProviderConfig.Protocol = openai.ProviderProtocolAnthropic
	}
	cleanup, err := extproxy.RegisterRequest(req, openai.ProviderProtocolAnthropic)
	if err != nil {
		return nil, fmt.Errorf("provider_config: %w", err)
	}
	return cleanup, nil
}

// claudeProviderEnv returns a copy of the turn's env with the loopback proxy
// URL and placeholder auth token. The real key stays in the driver's extproxy
// route; cleanEnv strips the node's subscription OAuth token for this turn and
// avoids injecting ANTHROPIC_API_KEY alongside ANTHROPIC_AUTH_TOKEN.
func claudeProviderEnv(env map[string]string, cfg *openai.ProviderConfig) map[string]string {
	if cfg == nil {
		return env
	}
	out := make(map[string]string, len(env)+2)
	for k, v := range env {
		out[k] = v
	}
	out["ANTHROPIC_BASE_URL"] = cfg.ProxyBaseURL
	out["ANTHROPIC_AUTH_TOKEN"] = cfg.ProxyNonce
	return out
}

func hasClaudeProviderEnv(extra map[string]string) bool {
	if extra == nil {
		return false
	}
	return extra["ANTHROPIC_BASE_URL"] != "" || extra["ANTHROPIC_AUTH_TOKEN"] != ""
}

// claudeAutoCompactPct converts the platform's max_context_tokens into Claude
// Code's native auto-compact percentage. Claude Code's window is 200K on the
// standard models and 1M on the long-window ones; a percentage derived from the
// wrong base would either never fire or fire far too early. Without a reliable
// window size we only handle caps below 200K against the 200K base; larger caps
// are left to the platform's x_context_tokens hard backstop instead.
func claudeAutoCompactPct(maxContextTokens int) int {
	if maxContextTokens <= 0 || maxContextTokens >= 200000 {
		return 0
	}
	pct := maxContextTokens * 100 / 200000
	if pct < 20 {
		pct = 20
	}
	if pct > 95 {
		pct = 95
	}
	return pct
}

// claudeContextEnv returns a copy of env with CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
// set from max_context_tokens, or removed when this turn sets no usable cap, so
// a stale value can never survive into the child process.
func claudeContextEnv(env map[string]string, maxContextTokens int) map[string]string {
	out := make(map[string]string, len(env)+1)
	for k, v := range env {
		if k == "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" {
			continue
		}
		out[k] = v
	}
	if pct := claudeAutoCompactPct(maxContextTokens); pct > 0 {
		out["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = strconv.Itoa(pct)
	}
	return out
}

// cleanupBox lets the turn handler defer cleanup while ownership moves to a
// long-lived background Claude process if the turn enters its live phase.
type cleanupBox struct {
	mu sync.Mutex
	fn func()
}

func newCleanupBox(fn func()) *cleanupBox {
	return &cleanupBox{fn: fn}
}

func (b *cleanupBox) run() {
	if b == nil {
		return
	}
	b.mu.Lock()
	fn := b.fn
	b.fn = nil
	b.mu.Unlock()
	if fn != nil {
		fn()
	}
}

// take moves cleanup ownership out of the box (used when a background live
// process outlives the turn handler). A later run is a no-op.
func (b *cleanupBox) take() func() {
	if b == nil {
		return nil
	}
	b.mu.Lock()
	fn := b.fn
	b.fn = nil
	b.mu.Unlock()
	return fn
}
