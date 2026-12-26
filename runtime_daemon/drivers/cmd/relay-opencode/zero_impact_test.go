package main

import (
	"encoding/json"
	"reflect"
	"testing"

	"clawrelay-api/pkg/openai"
)

// Zero-impact: the driver only reports x_context_tokens. An unknown
// max_context_tokens request field (omitted or 0) changes nothing about the
// opencode invocation (args, env, OPENCODE_CONFIG_CONTENT).
func TestUnsetMaxContextTokensLeavesOpencodeInvocationUnchanged(t *testing.T) {
	work := t.TempDir()
	decode := func(extra string) *openai.ChatCompletionRequest {
		t.Helper()
		body := `{"model":"opencode/opencode-go/kimi-k3","session_id":"s-zero","working_dir":` + mustEncode(work) + `,"effort":"high","permission_mode":"read-only","env_vars":{"COREMAN_CHAT_TYPE":"single","COREMAN_PLATFORM":"feishu","COREMAN_COLLABORATION_URL":"https://example.test/collab"},"messages":[{"role":"system","content":"rules"},{"role":"user","content":"hi"}]` + extra + `}`
		var req openai.ChatCompletionRequest
		if err := json.Unmarshal([]byte(body), &req); err != nil {
			t.Fatal(err)
		}
		return &req
	}
	uploads := t.TempDir()
	omitted := buildInput(decode(""), "opencode/opencode-go/kimi-k3", "", uploads, "/rules.md")
	zero := buildInput(decode(`,"max_context_tokens":0`), "opencode/opencode-go/kimi-k3", "", uploads, "/rules.md")
	if !reflect.DeepEqual(omitted, zero) {
		t.Fatalf("max_context_tokens=0 changed opencodeInput:\nomitted: %+v\nzero: %+v", omitted, zero)
	}
	if len(omitted.Args) == 0 || omitted.Env["OPENCODE_CONFIG_CONTENT"] == "" {
		t.Fatalf("unexpected invocation: %+v", omitted)
	}
	cleanOmitted := cleanEnv(map[string]string{"OPENCODE_CONFIG_CONTENT": omitted.Env["OPENCODE_CONFIG_CONTENT"]})
	cleanZero := cleanEnv(map[string]string{"OPENCODE_CONFIG_CONTENT": zero.Env["OPENCODE_CONFIG_CONTENT"]})
	if !reflect.DeepEqual(cleanOmitted, cleanZero) {
		t.Fatal("max_context_tokens=0 changed the child environment")
	}
}

func mustEncode(v any) string {
	data, _ := json.Marshal(v)
	return string(data)
}
