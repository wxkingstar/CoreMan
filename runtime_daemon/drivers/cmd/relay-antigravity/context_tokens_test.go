package main

import (
	"encoding/json"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// x_context_tokens reports the used figure of the latest ACP usage_update
// (single-request context occupancy), in both streaming and non-streaming
// responses, without changing anything passed to agy.
func TestReportsLastUsageUpdateContextTokens(t *testing.T) {
	newFake(t, "context")
	work := t.TempDir()
	body := map[string]any{
		"model":          "antigravity/gemini-4-neon",
		"stream":         true,
		"stream_options": map[string]bool{"include_usage": true},
		"session_id":     "s-ctx",
		"working_dir":    work,
		"messages":       []map[string]any{{"role": "user", "content": "hi"}},
	}
	rec := post(t, body)
	s := summarize(t, rec.Body.String())
	if s.usage == nil || s.usage.ContextTokens != 222 {
		t.Fatalf("stream usage = %+v, want x_context_tokens 222", s.usage)
	}
	if !strings.Contains(rec.Body.String(), `"x_context_tokens":222`) {
		t.Fatalf("stream body missing x_context_tokens: %s", rec.Body.String())
	}

	// Non-streaming response carries the same usage field.
	newFake(t, "context")
	body["stream"] = false
	body["session_id"] = "s-ctx-ns"
	rec = post(t, body)
	var resp openai.ChatCompletionResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp.Usage == nil || resp.Usage.ContextTokens != 222 {
		t.Fatalf("non-stream usage = %+v, want x_context_tokens 222", resp.Usage)
	}
}
