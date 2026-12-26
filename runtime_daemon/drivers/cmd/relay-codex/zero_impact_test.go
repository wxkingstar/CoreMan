package main

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

func decodeRequest(t *testing.T, body string) *openai.ChatCompletionRequest {
	t.Helper()
	var req openai.ChatCompletionRequest
	if err := json.Unmarshal([]byte(body), &req); err != nil {
		t.Fatal(err)
	}
	return &req
}

// Zero-impact: the driver only reports x_context_tokens. An unknown
// max_context_tokens request field (omitted or 0) changes nothing about the
// resolved codex invocation (args, env, config) or app-server requests.
func TestUnsetMaxContextTokensLeavesCodexInputUnchanged(t *testing.T) {
	work := t.TempDir()
	body := func(extra string) string {
		return `{"model":"codex/gpt-6.2-sol","session_id":"s-zero","working_dir":` + mustJSON(work) + `,"effort":"high","env_vars":{"BOT_TOKEN_DEMO":"tok"},"messages":[{"role":"system","content":"rules"},{"role":"user","content":"hi"}]` + extra + `}`
	}
	omitted := buildCodexInput(decodeRequest(t, body("")), "codex/gpt-6.2-sol", "", "")
	zero := buildCodexInput(decodeRequest(t, body(`,"max_context_tokens":0`)), "codex/gpt-6.2-sol", "", "")
	if !reflect.DeepEqual(omitted, zero) {
		t.Fatalf("max_context_tokens=0 changed codexInput:\nomitted: %+v\nzero: %+v", omitted, zero)
	}
	if len(omitted.Args) == 0 || omitted.App == nil {
		t.Fatalf("unexpected invocation: %+v", omitted)
	}

	// Without any platform cap the original compaction rule is unchanged.
	writeContextRollout(t, "t-zero-impact", 300000, 475000)
	if job := ensureCompaction("t-zero-impact", "", "", ""); job != nil {
		t.Fatal("below the window share must not compact")
	}
}

func mustJSON(v any) string {
	data, _ := json.Marshal(v)
	return string(data)
}

func TestUnsetMaxContextTokensLeavesAppServerRequestsUnchanged(t *testing.T) {
	withSessionState(t)
	fakeCodex(t, appServerStub("", answerOn("fresh-thread", "answer")))
	work := t.TempDir()

	run := func(sessionID string, extra string) string {
		t.Helper()
		logPath := filepath.Join(t.TempDir(), "app.log")
		t.Setenv("APPLOG", logPath)
		body := `{"model":"codex/m","stream":true,"session_id":"` + sessionID + `","working_dir":` + mustJSON(work) + `,"env_vars":{"BOT_TOKEN_DEMO":"tok"},"messages":[{"role":"system","content":"RULES-MARKER"},{"role":"user","content":"hi"}]` + extra + `}`
		req := decodeRequest(t, body)
		input := buildCodexInput(req, "codex/m", "", "")
		rec := httptest.NewRecorder()
		handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "m", true, work, req.EnvVars, sessionID, nil)
		if !strings.Contains(rec.Body.String(), "answer") {
			t.Fatalf("turn failed: %s", rec.Body.String())
		}
		data, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}

	omitted := run("s-app-omitted", "")
	zero := run("s-app-zero", `,"max_context_tokens":0`)
	if omitted == "" || omitted != zero {
		t.Fatalf("max_context_tokens=0 changed app-server launch/config:\nomitted:\n%s\nzero:\n%s", omitted, zero)
	}
	if !strings.Contains(omitted, "ARGS app-server ENV ") {
		t.Fatalf("app-server launch args/env changed:\n%s", omitted)
	}
}
