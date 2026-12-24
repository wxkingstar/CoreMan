package main

import (
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

func envValue(env []string, key string) (string, bool) {
	prefix := key + "="
	for _, entry := range env {
		if strings.HasPrefix(entry, prefix) {
			return strings.TrimPrefix(entry, prefix), true
		}
	}
	return "", false
}

func TestClaudeProviderUsesModelID(t *testing.T) {
	req := &openai.ChatCompletionRequest{
		ProviderConfig: &openai.ProviderConfig{
			Protocol:     openai.ProviderProtocolAnthropic,
			ModelID:      "claude-sonnet-4-6",
			ProxyBaseURL: "http://127.0.0.1:1234/p/turn",
			ProxyNonce:   "nonce-1",
		},
	}
	args, _ := buildClaudeArgs(req, "claude/old-model", textPrompt("hi"), "")
	for i := 0; i+1 < len(args); i++ {
		if args[i] == "--model" {
			if args[i+1] != "claude-sonnet-4-6" {
				t.Fatalf("--model = %q, want provider model_id", args[i+1])
			}
			return
		}
	}
	t.Fatalf("--model missing from args: %v", args)
}

func TestClaudeProviderEnvStripsOAuthAndInheritedAnthropic(t *testing.T) {
	t.Setenv("CLAUDE_CONFIG_DIR", "/tmp/coreman-claude-seat")
	t.Setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-subscription-secret")
	t.Setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
	t.Setenv("ANTHROPIC_AUTH_TOKEN", "inherited-auth-token")
	t.Setenv("ANTHROPIC_API_KEY", "inherited-api-key")
	t.Setenv("ANTHROPIC_MODEL", "inherited-model")
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")

	cfg := &openai.ProviderConfig{
		Protocol:     openai.ProviderProtocolAnthropic,
		ModelID:      "claude-sonnet-4-6",
		ProxyBaseURL: "http://127.0.0.1:4321/p/abc",
		ProxyNonce:   "placeholder-nonce",
	}
	envVars := claudeProviderEnv(map[string]string{
		"COREMAN_USER_LOGIN": "alice",
		"ANTHROPIC_API_KEY":  "request-api-key",
		"ANTHROPIC_MODEL":    "request-model",
	}, cfg)
	env := cleanEnv(envVars)
	joined := strings.Join(env, "\n")

	if got, _ := envValue(env, "CLAUDE_CONFIG_DIR"); got != "/tmp/coreman-claude-seat" {
		t.Fatalf("CLAUDE_CONFIG_DIR not preserved: %q", got)
	}
	if got, _ := envValue(env, "ANTHROPIC_BASE_URL"); got != "http://127.0.0.1:4321/p/abc" {
		t.Fatalf("ANTHROPIC_BASE_URL = %q", got)
	}
	if got, _ := envValue(env, "ANTHROPIC_AUTH_TOKEN"); got != "placeholder-nonce" {
		t.Fatalf("ANTHROPIC_AUTH_TOKEN = %q", got)
	}
	if got, ok := envValue(env, "ANTHROPIC_API_KEY"); ok {
		t.Fatalf("provider turn must not set ANTHROPIC_API_KEY alongside ANTHROPIC_AUTH_TOKEN, got %q", got)
	}
	if got, _ := envValue(env, "COREMAN_USER_LOGIN"); got != "alice" {
		t.Fatalf("ordinary env lost: %q", got)
	}
	for _, secret := range []string{"oauth-subscription-secret", "inherited-auth-token", "inherited-api-key", "inherited-model", "request-api-key", "request-model", "api.anthropic.com", "COREMAN_CA_FILE", "trust.pem"} {
		if strings.Contains(joined, secret) {
			t.Fatalf("provider turn leaked %q: %s", secret, joined)
		}
	}
}

func TestClaudeCleanEnvAlwaysStripsNodeCAFile(t *testing.T) {
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")
	env := cleanEnv(map[string]string{"ANTHROPIC_API_KEY": "should-not-leak"})
	if strings.Contains(strings.Join(env, "\n"), "COREMAN_CA_FILE") {
		t.Fatal("COREMAN_CA_FILE must not reach the CLI or its children")
	}
}

func TestClaudeNormalTurnKeepsOAuthToken(t *testing.T) {
	t.Setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-subscription-secret")
	env := cleanEnv(nil)
	if got, ok := envValue(env, "CLAUDE_CODE_OAUTH_TOKEN"); !ok || got != "oauth-subscription-secret" {
		t.Fatalf("normal turn must keep the node OAuth token, got %q ok=%v", got, ok)
	}
}

func TestSetupClaudeProviderRegistersAndValidates(t *testing.T) {
	req := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Slug:     "my-gw",
		Protocol: openai.ProviderProtocolAnthropic,
		BaseURL:  "https://gateway.example.com",
		APIKey:   "sk-real",
		ModelID:  "claude-sonnet-4-6",
	}}
	cleanup, err := setupClaudeProvider(req)
	if err != nil {
		t.Fatal(err)
	}
	cleanup()
	if !strings.HasPrefix(req.ProviderConfig.ProxyBaseURL, "http://127.0.0.1:") || req.ProviderConfig.ProxyNonce == "" {
		t.Fatalf("proxy not registered: %+v", req.ProviderConfig)
	}

	bad := &openai.ChatCompletionRequest{ProviderConfig: &openai.ProviderConfig{
		Protocol: openai.ProviderProtocolOpenAIChat,
		BaseURL:  "https://gateway.example.com",
		APIKey:   "sk-real",
		ModelID:  "gpt-5.4",
	}}
	if _, err := setupClaudeProvider(bad); err == nil {
		t.Fatal("claude must reject non-anthropic protocols")
	}
	if _, err := setupClaudeProvider(&openai.ChatCompletionRequest{}); err != nil {
		t.Fatalf("no provider_config must be a no-op: %v", err)
	}
}
