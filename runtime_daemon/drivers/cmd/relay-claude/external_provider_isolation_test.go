package main

import (
	"os"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// This backend does not support external model providers. An ordinary turn
// must receive exactly the pre-provider CLI args and environment, and the
// node's COREMAN_CA_FILE trust bundle must never reach the CLI.
func TestClaudeUnconfiguredProviderLeavesCliInvocationUnchanged(t *testing.T) {
	t.Setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-subscription-secret")
	t.Setenv("ANTHROPIC_MODEL", "claude-opus-5-6")
	t.Setenv("COREMAN_USER_LOGIN", "alice")
	t.Setenv("COREMAN_COLLABORATION_URL", "https://mcp.example.com/c")
	t.Setenv("COREMAN_COLLABORATION_TOKEN", "collab-token")

	req := &openai.ChatCompletionRequest{
		Model:    "claude/claude-opus-5-6",
		Messages: []openai.ChatMessage{*openai.NewChatMessage("user", "hi")},
	}
	args, stdin := buildClaudeArgs(req, "claude-opus-5-6", textPrompt("hi"), "rules")
	if stdin == "" {
		t.Fatal("prompt missing")
	}
	joined := strings.Join(args, "\n")
	for _, forbidden := range []string{"model_provider", "coreman_ext", "COREMAN_EXT_API_KEY"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("unexpected provider arg %q in claude args: %v", forbidden, args)
		}
	}
	var want []string
	for _, e := range os.Environ() {
		if strings.HasPrefix(e, "CLAUDECODE=") || strings.HasPrefix(e, "COREMAN_COLLABORATION_") || strings.HasPrefix(e, "COREMAN_BOT_HELP_") || strings.HasPrefix(e, "COREMAN_FEISHU_PERSONAL_") || strings.HasPrefix(e, "COREMAN_FEISHU_DOCS_") || strings.HasPrefix(e, "COREMAN_WECOM_PERSONAL_") || strings.HasPrefix(e, "COREMAN_SYSTEMS_MCP_") || strings.HasPrefix(e, "COREMAN_SYSTEM_MCP") {
			continue
		}
		want = append(want, e)
	}
	want = append(want, todoToolsEnv)
	got := cleanEnv(map[string]string{})
	if strings.Join(got, "\x00") != strings.Join(want, "\x00") {
		t.Fatalf("unconfigured cleanEnv changed:\ngot:  %v\nwant: %v", got, want)
	}
}

func TestClaudeCleanEnvStripsNodeCAFile(t *testing.T) {
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")
	env := cleanEnv(map[string]string{"COREMAN_CA_FILE": "/request/ca.pem", "OK": "1"})
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "COREMAN_CA_FILE") || strings.Contains(joined, "trust.pem") {
		t.Fatalf("COREMAN_CA_FILE reached claude: %s", joined)
	}
}
