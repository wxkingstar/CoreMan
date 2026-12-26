package main

import (
	"os"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// This backend does not support external model providers. An ordinary turn
// must receive exactly the pre-provider CLI args, app-server config and
// environment, and the node's COREMAN_CA_FILE must never reach the CLI.
func TestCodexUnconfiguredProviderLeavesCliInvocationUnchanged(t *testing.T) {
	dir := t.TempDir()
	req := &openai.ChatCompletionRequest{
		SessionID:  "s-plain",
		Model:      "codex/gpt-5.4",
		Messages:   []openai.ChatMessage{*openai.NewChatMessage("user", "hi")},
		WorkingDir: dir,
	}
	input := buildCodexInput(req, "codex/gpt-5.4", "", dir)
	joined := strings.Join(input.Args, "\n")
	for _, forbidden := range []string{"model_provider", "coreman_ext", "COREMAN_EXT_API_KEY"} {
		if strings.Contains(joined, forbidden) {
			t.Fatalf("unexpected provider arg %q in codex args: %v", forbidden, input.Args)
		}
	}
	if input.App == nil {
		t.Fatalf("app turn missing: %+v", input)
	}
	for key := range input.App.Config {
		if strings.Contains(key, "model_provider") {
			t.Fatalf("unexpected provider key %q in thread config", key)
		}
	}
	if _, ok := input.Env["COREMAN_EXT_API_KEY"]; ok {
		t.Fatal("unexpected COREMAN_EXT_API_KEY in codex env")
	}
	var want []string
	for _, e := range os.Environ() {
		if strings.HasPrefix(e, "CODEX_RUN_ID=") || strings.HasPrefix(e, "CODEX_SESSION_ID=") || strings.HasPrefix(e, "COREMAN_COLLABORATION_") || strings.HasPrefix(e, "COREMAN_BOT_HELP_") || strings.HasPrefix(e, "COREMAN_FEISHU_PERSONAL_") || strings.HasPrefix(e, "COREMAN_FEISHU_DOCS_") || strings.HasPrefix(e, "COREMAN_WECOM_PERSONAL_") || strings.HasPrefix(e, "COREMAN_SYSTEMS_MCP_") || strings.HasPrefix(e, "COREMAN_SYSTEM_MCP") {
			continue
		}
		want = append(want, e)
	}
	got := cleanEnv(nil)
	if strings.Join(got, "\x00") != strings.Join(want, "\x00") {
		t.Fatalf("unconfigured cleanEnv changed:\ngot:  %v\nwant: %v", got, want)
	}
}

func TestCodexCleanEnvStripsNodeCAFile(t *testing.T) {
	t.Setenv("COREMAN_CA_FILE", "/data/trust.pem")
	env := cleanEnv(map[string]string{"COREMAN_CA_FILE": "/request/ca.pem", "OK": "1"})
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "COREMAN_CA_FILE") || strings.Contains(joined, "trust.pem") {
		t.Fatalf("COREMAN_CA_FILE reached codex: %s", joined)
	}
}
