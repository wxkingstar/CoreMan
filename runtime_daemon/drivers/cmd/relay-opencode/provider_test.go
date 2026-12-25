package main

import (
	"encoding/json"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

func TestOpencodeProviderInput(t *testing.T) {
	for _, tc := range []struct {
		protocol string
		npm      string
	}{
		{openai.ProviderProtocolAnthropic, "@ai-sdk/anthropic"},
		{openai.ProviderProtocolOpenAIResponses, "@ai-sdk/openai"},
		{openai.ProviderProtocolOpenAIChat, "@ai-sdk/openai-compatible"},
	} {
		t.Run(tc.protocol, func(t *testing.T) {
			useGeneration(t, 2)
			req := &openai.ChatCompletionRequest{
				Effort:   "high",
				Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage("\"hi\"")}},
				ProviderConfig: &openai.ProviderConfig{
					Slug:     "my-gw",
					Protocol: tc.protocol,
					BaseURL:  "https://gateway.example.com/v1",
					APIKey:   "sk-real",
					ModelID:  "gpt-5.4",
				},
			}
			cleanup, err := setupOpencodeProvider(req)
			if err != nil {
				t.Fatal(err)
			}
			defer cleanup()

			input := buildInput(req, "opencode/ext/my-gw/gpt-5.4", "", "", "")
			args := strings.Join(input.Args, " ")
			if !strings.Contains(args, "--model coreman_ext/gpt-5.4") {
				t.Fatalf("args missing provider model: %q", args)
			}
			if strings.Contains(args, "#high") || strings.Contains(args, "--variant") {
				t.Fatalf("provider turn should not add a subscription model variant: %q", args)
			}
			if got := input.Env["COREMAN_EXT_API_KEY"]; got != req.ProviderConfig.ProxyNonce || got == "" {
				t.Fatalf("COREMAN_EXT_API_KEY = %q, want nonce %q", got, req.ProviderConfig.ProxyNonce)
			}

			raw, ok := input.Env["OPENCODE_CONFIG_CONTENT"]
			if !ok {
				t.Fatal("OPENCODE_CONFIG_CONTENT missing")
			}
			var cfg struct {
				Provider map[string]struct {
					Name    string `json:"name"`
					NPM     string `json:"npm"`
					Options struct {
						BaseURL string `json:"baseURL"`
						APIKey  string `json:"apiKey"`
					} `json:"options"`
					Models map[string]struct {
						Name string `json:"name"`
					} `json:"models"`
				} `json:"provider"`
			}
			if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
				t.Fatalf("invalid OPENCODE_CONFIG_CONTENT: %v\n%s", err, raw)
			}
			provider, ok := cfg.Provider["coreman_ext"]
			if !ok {
				t.Fatalf("coreman_ext provider missing: %s", raw)
			}
			if provider.NPM != tc.npm {
				t.Fatalf("npm = %q, want %q", provider.NPM, tc.npm)
			}
			if provider.Options.BaseURL != req.ProviderConfig.ProxyBaseURL {
				t.Fatalf("options.baseURL = %q, want %q", provider.Options.BaseURL, req.ProviderConfig.ProxyBaseURL)
			}
			if provider.Options.APIKey != "{env:COREMAN_EXT_API_KEY}" {
				t.Fatalf("options.apiKey = %q", provider.Options.APIKey)
			}
			if _, ok := provider.Models["gpt-5.4"]; !ok {
				t.Fatalf("models missing model_id: %s", raw)
			}
			if strings.Contains(raw, "sk-real") {
				t.Fatalf("real api key leaked into OPENCODE_CONFIG_CONTENT: %s", raw)
			}
		})
	}
}

func TestOpencodeProviderRejectsUnknownProtocol(t *testing.T) {
	req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Protocol: "bogus",
		BaseURL:  "https://gateway.example.com",
		APIKey:   "sk-real",
		ModelID:  "m",
	}}
	if _, err := setupOpencodeProvider(req); err == nil {
		t.Fatal("unknown protocol must be rejected")
	}
}

func TestOpencodeBuilderDoesNotRegisterProxyImplicitly(t *testing.T) {
	req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Protocol: openai.ProviderProtocolOpenAIChat,
		BaseURL:  "https://gateway.example.com/v1",
		APIKey:   "sk-real",
		ModelID:  "gpt-5.4",
	}}
	_ = buildInput(req, "opencode/ext/gw/gpt-5.4", "", "", "")
	if req.ProviderConfig.ProxyBaseURL != "" || req.ProviderConfig.ProxyNonce != "" {
		t.Fatal("builders must not register a proxy route without handler-owned cleanup")
	}
}

func TestOpencodeCleanEnvKeepsDBAndStripsProviderToken(t *testing.T) {
	useGeneration(t, 2)
	t.Setenv("OPENCODE_DB", "/data/opencode/opencode.db")
	t.Setenv(seatHomeEnv, "")
	t.Setenv("COREMAN_EXT_API_KEY", "stale-driver-env")
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")
	env := strings.Join(cleanEnv(map[string]string{"COREMAN_EXT_API_KEY": "request-supplied", "COREMAN_CA_FILE": "/request/ca.pem", "COREMAN_USER_LOGIN": "alice"}), "\n")
	if strings.Contains(env, "COREMAN_EXT_API_KEY") {
		t.Fatalf("placeholder token must only come from input.Env: %s", env)
	}
	if strings.Contains(env, "COREMAN_CA_FILE") {
		t.Fatalf("node CA file must not reach the CLI: %s", env)
	}
	if !strings.Contains(env, "OPENCODE_DB=/data/opencode/opencode.db") {
		t.Fatalf("OPENCODE_DB must be preserved: %s", env)
	}
	if !strings.Contains(env, "COREMAN_USER_LOGIN=alice") {
		t.Fatalf("ordinary env lost: %s", env)
	}
}

func TestOpencodeNormalTurnHasNoProviderSection(t *testing.T) {
	req := &openai.ChatCompletionRequest{Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage("\"hi\"")}}}
	cfg, _ := buildTurnConfig(req, "")
	if strings.Contains(cfg, "\"provider\"") {
		t.Fatalf("normal turn must not add a provider section: %s", cfg)
	}
}

func TestOpencodeProviderModelGetsContextLimit(t *testing.T) {
	for _, tc := range []struct {
		name       string
		maxContext int
		wantLimit  bool
		wantOutput int
	}{
		{"large cap uses default output", 100000, true, 16384},
		{"small cap shrinks output", 8000, true, 2000},
		{"no cap omits limit", 0, false, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &openai.ChatCompletionRequest{
				MaxContextTokens: tc.maxContext,
				ProviderConfig: &openai.ProviderConfig{
					Protocol: openai.ProviderProtocolAnthropic,
					ModelID:  "claude-sonnet-4-6",
				},
			}
			raw, _ := buildTurnConfig(req, "")
			var cfg struct {
				Provider map[string]struct {
					Models map[string]struct {
						Limit *struct {
							Context int `json:"context"`
							Output  int `json:"output"`
						} `json:"limit"`
					} `json:"models"`
				} `json:"provider"`
			}
			if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
				t.Fatalf("invalid OPENCODE_CONFIG_CONTENT: %v\n%s", err, raw)
			}
			model, ok := cfg.Provider["coreman_ext"].Models["claude-sonnet-4-6"]
			if !ok {
				t.Fatalf("provider model missing: %s", raw)
			}
			if !tc.wantLimit {
				if model.Limit != nil {
					t.Fatalf("limit = %+v, want omitted", model.Limit)
				}
				return
			}
			if model.Limit == nil {
				t.Fatalf("limit missing: %s", raw)
			}
			if model.Limit.Context != tc.maxContext {
				t.Fatalf("limit.context = %d, want %d", model.Limit.Context, tc.maxContext)
			}
			if model.Limit.Output != tc.wantOutput || model.Limit.Output >= tc.maxContext {
				t.Fatalf("limit.output = %d, want %d (< context %d)", model.Limit.Output, tc.wantOutput, tc.maxContext)
			}
		})
	}
}
