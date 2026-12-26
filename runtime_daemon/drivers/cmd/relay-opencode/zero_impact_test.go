package main

import (
	"encoding/json"
	"reflect"
	"testing"

	"clawrelay-api/pkg/openai"
)

// Zero-impact: without max_context_tokens (omitted or 0), opencode receives the
// exact same args, env and OPENCODE_CONFIG_CONTENT as before the feature.
func TestUnsetMaxContextTokensLeavesOpencodeInvocationUnchanged(t *testing.T) {
	work := t.TempDir()
	makeReq := func() *openai.ChatCompletionRequest {
		return &openai.ChatCompletionRequest{
			SessionID:      "s-zero",
			WorkingDir:     work,
			Model:          "opencode/opencode-go/kimi-k3",
			Effort:         "high",
			PermissionMode: "read-only",
			EnvVars: map[string]string{
				"COREMAN_CHAT_TYPE":         "single",
				"COREMAN_PLATFORM":          "feishu",
				"COREMAN_COLLABORATION_URL": "https://example.test/collab",
			},
			Messages: []openai.ChatMessage{
				{Role: "system", Content: json.RawMessage(`"rules"`)},
				{Role: "user", Content: json.RawMessage(`"hi"`)},
			},
		}
	}
	omittedReq := makeReq()
	zeroReq := makeReq()
	zeroReq.MaxContextTokens = 0
	uploads := t.TempDir()
	omitted := buildInput(omittedReq, "opencode/opencode-go/kimi-k3", "", uploads, "/rules.md")
	zero := buildInput(zeroReq, "opencode/opencode-go/kimi-k3", "", uploads, "/rules.md")
	if !reflect.DeepEqual(omitted, zero) {
		t.Fatalf("max_context_tokens=0 changed opencodeInput:\nomitted: %+v\nzero: %+v", omitted, zero)
	}
	if len(omitted.Args) == 0 || omitted.Env["OPENCODE_CONFIG_CONTENT"] == "" {
		t.Fatalf("unexpected invocation: %+v", omitted)
	}
	// The child env merged by launchOpencode is also identical.
	cleanOmitted := cleanEnv(map[string]string{"OPENCODE_CONFIG_CONTENT": omitted.Env["OPENCODE_CONFIG_CONTENT"]})
	cleanZero := cleanEnv(map[string]string{"OPENCODE_CONFIG_CONTENT": zero.Env["OPENCODE_CONFIG_CONTENT"]})
	if !reflect.DeepEqual(cleanOmitted, cleanZero) {
		t.Fatal("max_context_tokens=0 changed the child environment")
	}
}
