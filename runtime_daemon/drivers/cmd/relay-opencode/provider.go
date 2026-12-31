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

// opencodeProviderConfig builds the turnConfig provider section. The API key
// is an env reference so the real credential never appears in the JSON.
func opencodeProviderConfig(cfg *openai.ProviderConfig) map[string]any {
	if cfg == nil {
		return nil
	}
	npm := "@ai-sdk/openai-compatible"
	switch cfg.Protocol {
	case openai.ProviderProtocolAnthropic:
		npm = "@ai-sdk/anthropic"
	case openai.ProviderProtocolOpenAIResponses:
		npm = "@ai-sdk/openai"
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

// cloneProviderConfig copies the turn's provider configuration without the
// runtime loopback route the waiting request registered, so a detached
// compaction can register a route of its own from the original credentials.
func cloneProviderConfig(cfg *openai.ProviderConfig) *openai.ProviderConfig {
	if cfg == nil {
		return nil
	}
	out := *cfg
	out.ProxyBaseURL, out.ProxyNonce = "", ""
	out.AllowedModels = append([]string(nil), cfg.AllowedModels...)
	if cfg.ExtraHeaders != nil {
		out.ExtraHeaders = make(map[string]string, len(cfg.ExtraHeaders))
		for k, v := range cfg.ExtraHeaders {
			out.ExtraHeaders[k] = v
		}
	}
	return &out
}
