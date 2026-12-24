package main

import (
	"fmt"
	"strings"

	"clawrelay-api/pkg/extproxy"
	"clawrelay-api/pkg/openai"
)

// setupOpencodeProvider registers this turn's loopback provider proxy when
// the request carries a provider_config. OpenCode accepts all three upstream
// wire protocols.
func setupOpencodeProvider(req *openai.ChatCompletionRequest) (func(), error) {
	if req == nil || req.ProviderConfig == nil {
		return func() {}, nil
	}
	cleanup, err := extproxy.RegisterRequest(req,
		openai.ProviderProtocolAnthropic,
		openai.ProviderProtocolOpenAIResponses,
		openai.ProviderProtocolOpenAIChat,
	)
	if err != nil {
		return nil, fmt.Errorf("provider_config: %w", err)
	}
	return cleanup, nil
}

// ensureOpencodeProvider lazily registers a route for direct builder callers
// (unit tests, fork/retry helpers) that did not go through the HTTP handler.
func ensureOpencodeProvider(req *openai.ChatCompletionRequest) {
	if req == nil || req.ProviderConfig == nil {
		return
	}
	if req.ProviderConfig.ProxyBaseURL != "" && req.ProviderConfig.ProxyNonce != "" {
		return
	}
	_, _ = extproxy.RegisterRequest(req,
		openai.ProviderProtocolAnthropic,
		openai.ProviderProtocolOpenAIResponses,
		openai.ProviderProtocolOpenAIChat,
	)
}

// opencodeProviderConfig builds the turnConfig provider section. The API key
// is an env reference so the real credential never appears in the JSON.
func opencodeProviderConfig(cfg *openai.ProviderConfig) map[string]any {
	if cfg == nil {
		return nil
	}
	npm := "@ai-sdk/openai-compatible"
	if cfg.Protocol == openai.ProviderProtocolAnthropic {
		npm = "@ai-sdk/anthropic"
	}
	models := map[string]any{}
	if cfg.ModelID != "" {
		models[cfg.ModelID] = map[string]any{"name": cfg.ModelID}
	}
	return map[string]any{
		"coreman_ext": map[string]any{
			"name": "coreman_ext",
			"npm":  npm,
			"options": map[string]any{
				"baseURL": cfg.ProxyBaseURL,
				"apiKey":  "{env:COREMAN_EXT_API_KEY}",
			},
			"models": models,
		},
	}
}

func opencodeProviderModel(cfg *openai.ProviderConfig) string {
	if cfg == nil {
		return ""
	}
	modelID := strings.TrimSpace(cfg.ModelID)
	if modelID == "" {
		return ""
	}
	return "coreman_ext/" + modelID
}
