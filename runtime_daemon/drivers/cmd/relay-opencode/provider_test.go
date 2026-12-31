package main

import (
	"encoding/json"
	"os"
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

// Unconfigured provider turns must not add provider config or env keys.
func TestOpencodeUnconfiguredProviderLeavesCliInvocationUnchanged(t *testing.T) {
	req := &openai.ChatCompletionRequest{
		Model:   "opencode/model-x",
		EnvVars: map[string]string{"COREMAN_USER_LOGIN": "alice"},
	}
	raw, _ := buildTurnConfig(req, "")
	var cfg map[string]any
	if err := json.Unmarshal([]byte(raw), &cfg); err != nil {
		t.Fatalf("turn config invalid JSON: %v", err)
	}
	if _, ok := cfg["provider"]; ok {
		t.Fatalf("unconfigured turn config must not contain provider: %s", raw)
	}
	input := buildInput(req, "opencode/model-x", "sess", "", "")
	if _, ok := input.Env["COREMAN_EXT_API_KEY"]; ok {
		t.Fatal("unconfigured opencode env contains COREMAN_EXT_API_KEY")
	}
	for k := range input.Env {
		if strings.HasPrefix(k, "COREMAN_EXT_") || k == "COREMAN_CA_FILE" {
			t.Fatalf("unconfigured opencode leaked %q", k)
		}
	}
	if opencodeProviderConfig(nil) != nil || opencodeProviderModel(nil) != "" {
		t.Fatal("provider helpers must be no-ops when unconfigured")
	}
	// Baseline of the pre-provider cleanEnv filter.
	var want []string
	hasFilewatcherSetting := false
	for _, e := range os.Environ() {
		if strings.HasPrefix(e, "COREMAN_COLLABORATION_") || strings.HasPrefix(e, "COREMAN_BOT_HELP_") || strings.HasPrefix(e, "COREMAN_FEISHU_PERSONAL_") || strings.HasPrefix(e, "COREMAN_FEISHU_DOCS_") || strings.HasPrefix(e, "COREMAN_WECOM_PERSONAL_") || strings.HasPrefix(e, "COREMAN_SYSTEMS_MCP_") || strings.HasPrefix(e, "COREMAN_SYSTEM_MCP") || strings.HasPrefix(e, "OPENCODE_CONFIG_CONTENT=") || strings.HasPrefix(e, "OPENCODE_PERMISSION=") || strings.HasPrefix(e, seatHomeEnv+"=") {
			continue
		}
		if strings.HasPrefix(e, "OPENCODE_DISABLE_FILEWATCHER=") || strings.HasPrefix(e, "OPENCODE_FILEWATCHER_DISABLE=") {
			hasFilewatcherSetting = true
		}
		want = append(want, e)
	}
	want = append(want, "OPENCODE_DISABLE_AUTOUPDATE=1")
	if !hasFilewatcherSetting {
		want = append(want, "OPENCODE_DISABLE_FILEWATCHER=1")
	}
	got := cleanEnv(map[string]string{})
	if strings.Join(got, "\x00") != strings.Join(want, "\x00") {
		t.Fatalf("unconfigured cleanEnv changed:\ngot:  %v\nwant: %v", got, want)
	}
}
