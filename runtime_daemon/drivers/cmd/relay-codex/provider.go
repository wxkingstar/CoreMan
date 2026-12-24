package main

import (
	"fmt"
	"strconv"
	"strings"

	"clawrelay-api/pkg/extproxy"
	"clawrelay-api/pkg/openai"
)

// setupCodexProvider registers this turn's loopback provider proxy when the
// request carries a provider_config. Codex supports the OpenAI responses and
// chat wire APIs only.
func setupCodexProvider(req *openai.ChatCompletionRequest) (func(), error) {
	if req == nil || req.ProviderConfig == nil {
		return func() {}, nil
	}
	cleanup, err := extproxy.RegisterRequest(req, openai.ProviderProtocolOpenAIResponses, openai.ProviderProtocolOpenAIChat)
	if err != nil {
		return nil, fmt.Errorf("provider_config: %w", err)
	}
	return cleanup, nil
}

// ensureCodexProvider lazily registers a route for direct builder callers
// (unit tests, fork/retry helpers) that did not go through the HTTP handler.
// The handler always registers first and owns cleanup.
func ensureCodexProvider(req *openai.ChatCompletionRequest) {
	if req == nil || req.ProviderConfig == nil {
		return
	}
	if req.ProviderConfig.ProxyBaseURL != "" && req.ProviderConfig.ProxyNonce != "" {
		return
	}
	_, _ = extproxy.RegisterRequest(req, openai.ProviderProtocolOpenAIResponses, openai.ProviderProtocolOpenAIChat)
}

func codexProviderArgs(cfg *openai.ProviderConfig) []string {
	if cfg == nil {
		return nil
	}
	wireAPI := "responses"
	if cfg.Protocol == openai.ProviderProtocolOpenAIChat {
		wireAPI = "chat"
	}
	return []string{
		"-c", `model_provider="coreman_ext"`,
		"-c", `model_providers.coreman_ext.name="coreman_ext"`,
		"-c", "model_providers.coreman_ext.base_url=" + strconv.Quote(cfg.ProxyBaseURL),
		"-c", `model_providers.coreman_ext.env_key="COREMAN_EXT_API_KEY"`,
		"-c", "model_providers.coreman_ext.wire_api=" + strconv.Quote(wireAPI),
	}
}

func codexProviderEnv(cfg *openai.ProviderConfig) map[string]string {
	if cfg == nil || strings.TrimSpace(cfg.ProxyNonce) == "" {
		return nil
	}
	return map[string]string{"COREMAN_EXT_API_KEY": cfg.ProxyNonce}
}
