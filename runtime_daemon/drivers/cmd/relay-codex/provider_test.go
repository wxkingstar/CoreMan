package main

import (
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

func TestCodexProviderArgsAndEnv(t *testing.T) {
	for _, tc := range []struct {
		protocol string
		wireAPI  string
	}{
		{openai.ProviderProtocolOpenAIResponses, "responses"},
		{openai.ProviderProtocolOpenAIChat, "chat"},
	} {
		t.Run(tc.protocol, func(t *testing.T) {
			req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
				Slug:     "my-gw",
				Protocol: tc.protocol,
				BaseURL:  "https://gateway.example.com/v1",
				APIKey:   "sk-real",
				ModelID:  "gpt-5.4",
			}}
			cleanup, err := setupCodexProvider(req)
			if err != nil {
				t.Fatal(err)
			}
			defer cleanup()

			input := buildCodexInput(req, "codex/gpt-5.4", "", "")
			tokens := strings.Join(input.Args, "\n")
			wantTokens := []string{
				"--model\ngpt-5.4",
				"-c\nmodel_provider=\"coreman_ext\"",
				"-c\nmodel_providers.coreman_ext.name=\"coreman_ext\"",
				"-c\nmodel_providers.coreman_ext.base_url=\"" + req.ProviderConfig.ProxyBaseURL + "\"",
				"-c\nmodel_providers.coreman_ext.env_key=\"COREMAN_EXT_API_KEY\"",
				"-c\nmodel_providers.coreman_ext.wire_api=\"" + tc.wireAPI + "\"",
			}
			for _, want := range wantTokens {
				if !strings.Contains(tokens, want) {
					t.Fatalf("args missing %q:\n%s", want, tokens)
				}
			}
			if strings.Contains(tokens, "codex/gpt-5.4") {
				t.Fatalf("provider turn must pass model_id bare, got:\n%s", tokens)
			}
			if got := input.Env["COREMAN_EXT_API_KEY"]; got != req.ProviderConfig.ProxyNonce || got == "" {
				t.Fatalf("COREMAN_EXT_API_KEY = %q, want nonce %q", got, req.ProviderConfig.ProxyNonce)
			}
			if got := req.ProviderConfig.ProxyBaseURL; !strings.HasPrefix(got, "http://127.0.0.1:") {
				t.Fatalf("proxy base URL = %q", got)
			}
		})
	}
}

func TestCodexProviderRejectsAnthropic(t *testing.T) {
	req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Protocol: openai.ProviderProtocolAnthropic,
		BaseURL:  "https://gateway.example.com",
		APIKey:   "sk-real",
		ModelID:  "claude-sonnet-4-6",
	}}
	if _, err := setupCodexProvider(req); err == nil {
		t.Fatal("codex must reject the anthropic protocol")
	}
}

func TestCodexBuilderDoesNotRegisterProxyImplicitly(t *testing.T) {
	req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Protocol: openai.ProviderProtocolOpenAIResponses,
		BaseURL:  "https://gateway.example.com/v1",
		APIKey:   "sk-real",
		ModelID:  "gpt-5.4",
	}}
	_ = buildCodexInput(req, "gpt-5.4", "", "")
	if req.ProviderConfig.ProxyBaseURL != "" || req.ProviderConfig.ProxyNonce != "" {
		t.Fatal("builders must not register a proxy route without handler-owned cleanup")
	}
}

func TestCodexCleanEnvStripsProviderPlaceholderToken(t *testing.T) {
	t.Setenv("COREMAN_EXT_API_KEY", "stale-driver-env")
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")
	env := strings.Join(cleanEnv(map[string]string{"COREMAN_EXT_API_KEY": "request-supplied", "COREMAN_CA_FILE": "/request/ca.pem", "COREMAN_USER_LOGIN": "alice"}), "\n")
	if strings.Contains(env, "COREMAN_EXT_API_KEY") {
		t.Fatalf("placeholder token must only come from input.Env: %s", env)
	}
	if strings.Contains(env, "COREMAN_CA_FILE") {
		t.Fatalf("node CA file must not reach the CLI: %s", env)
	}
	if !strings.Contains(env, "COREMAN_USER_LOGIN=alice") {
		t.Fatalf("ordinary env lost: %s", env)
	}
}
