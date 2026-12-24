package main

import (
	"fmt"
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
// URL and placeholder tokens. The real key stays in the driver's extproxy
// route; cleanEnv strips the node's subscription OAuth token for this turn.
func claudeProviderEnv(env map[string]string, cfg *openai.ProviderConfig) map[string]string {
	if cfg == nil {
		return env
	}
	out := make(map[string]string, len(env)+3)
	for k, v := range env {
		out[k] = v
	}
	out["ANTHROPIC_BASE_URL"] = cfg.ProxyBaseURL
	out["ANTHROPIC_AUTH_TOKEN"] = cfg.ProxyNonce
	out["ANTHROPIC_API_KEY"] = cfg.ProxyNonce
	return out
}

func hasClaudeProviderEnv(extra map[string]string) bool {
	if extra == nil {
		return false
	}
	return extra["ANTHROPIC_BASE_URL"] != "" || extra["ANTHROPIC_AUTH_TOKEN"] != "" || extra["ANTHROPIC_API_KEY"] != ""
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
