package main

import (
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// Zero-impact: without max_context_tokens (omitted or 0), codex gets the exact
// same resolved invocation (args, env, config) as before the context-limit
// feature, and the pre-turn compaction check keeps the original window rule.
func TestUnsetMaxContextTokensLeavesCodexInputUnchanged(t *testing.T) {
	work := t.TempDir()
	base := func() *openai.ChatCompletionRequest {
		return &openai.ChatCompletionRequest{
			SessionID:  "s-zero",
			WorkingDir: work,
			Model:      "codex/gpt-6.2-sol",
			Effort:     "high",
			EnvVars:    map[string]string{"BOT_TOKEN_DEMO": "tok"},
			Messages: []openai.ChatMessage{
				{Role: "system", Content: []byte(`"rules"`)},
				{Role: "user", Content: []byte(`"hi"`)},
			},
		}
	}
	omittedReq := base()
	zeroReq := base()
	zeroReq.MaxContextTokens = 0
	omitted := buildCodexInput(omittedReq, "codex/gpt-6.2-sol", "", "")
	zero := buildCodexInput(zeroReq, "codex/gpt-6.2-sol", "", "")
	if !reflect.DeepEqual(omitted, zero) {
		t.Fatalf("max_context_tokens=0 changed codexInput:\nomitted: %+v\nzero: %+v", omitted, zero)
	}
	if omitted.MaxContextTokens != 0 {
		t.Fatalf("MaxContextTokens = %d, want 0", omitted.MaxContextTokens)
	}
	if len(omitted.Args) == 0 || omitted.App == nil {
		t.Fatalf("unexpected invocation: %+v", omitted)
	}

	// No cap means no compaction when the thread is below 80% of its window.
	writeContextRollout(t, "t-zero-impact", 120000, 475000)
	if job := ensureCompaction("t-zero-impact", "", "", "", 0); job != nil {
		t.Fatal("unset max_context_tokens triggered compaction below the window share")
	}
}

func TestUnsetMaxContextTokensLeavesAppServerRequestsUnchanged(t *testing.T) {
	withSessionState(t)
	fakeCodex(t, appServerStub("", answerOn("fresh-thread", "answer")))
	work := t.TempDir()

	run := func(sessionID string, max int) string {
		t.Helper()
		logPath := filepath.Join(t.TempDir(), "app.log")
		t.Setenv("APPLOG", logPath)
		req := &openai.ChatCompletionRequest{
			SessionID:        sessionID,
			WorkingDir:       work,
			Model:            "codex/m",
			EnvVars:          map[string]string{"BOT_TOKEN_DEMO": "tok"},
			MaxContextTokens: max,
			Messages: []openai.ChatMessage{
				{Role: "system", Content: []byte(`"RULES-MARKER"`)},
				{Role: "user", Content: []byte(`"hi"`)},
			},
		}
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

	omitted := run("s-app-omitted", 0)
	zero := run("s-app-zero", 0)
	if omitted == "" || omitted != zero {
		t.Fatalf("max_context_tokens=0 changed app-server launch/config:\nomitted:\n%s\nzero:\n%s", omitted, zero)
	}
	if !strings.Contains(omitted, "ARGS app-server ENV ") {
		t.Fatalf("app-server launch args/env changed:\n%s", omitted)
	}
}
