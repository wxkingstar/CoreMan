package main

import (
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFinishReportsMainAssistantModel(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-model", 1700000000, "requested", "", identityMeter{}, "")
	for _, line := range []string{
		`{"type":"stream_event","event":{"type":"message_start","message":{"model":"claude-observed"}}}`,
		`{"type":"assistant","parent_tool_use_id":"tool_1","message":{"model":"claude-child"}}`,
		`{"type":"assistant","message":{"model":"<synthetic>"}}`,
		`{"type":"result","subtype":"success"}`,
	} {
		tr.feed(rec, rec, line, false)
	}
	body := rec.Body.String()
	if !strings.Contains(body, `"model":"requested"`) || !strings.Contains(body, `"x_actual_model":"claude-observed"`) {
		t.Fatalf("missing main assistant model in finish: %s", body)
	}
}

// TestSubagentTextIsNotReplyFallback: when a background subagent finishes, its
// final message (parent_tool_use_id set) arrives before the main agent streams
// anything; only the main agent's text may become the reply.
func TestSubagentTextIsNotReplyFallback(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-sub", 1700000000, "m", "", identityMeter{}, "")
	for _, line := range []string{
		`{"type":"assistant","parent_tool_use_id":"toolu_1","message":{"content":[{"type":"text","text":"SUBAGENT-OUTPUT"}]}}`,
		`{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"main reply"}}}`,
		`{"type":"assistant","message":{"content":[{"type":"text","text":"main reply"}]}}`,
		`{"type":"result","subtype":"success"}`,
	} {
		tr.feed(rec, rec, line, false)
	}
	body := rec.Body.String()
	if strings.Contains(body, "SUBAGENT-OUTPUT") {
		t.Fatalf("subagent text leaked into the reply: %s", body)
	}
	if strings.Count(body, "main reply") != 1 {
		t.Fatalf("main reply should appear exactly once: %s", body)
	}
}

// TestErrorResultSurfacesErrorText: a result with is_error=true and no prior
// streamed delta must emit the error explanation (claude puts it in Result)
// as a content delta before the finish chunk — not end an empty turn.
func TestErrorResultSurfacesErrorText(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-err", 1700000000, "haiku", "", identityMeter{}, "")

	line := `{"type":"result","subtype":"error_during_execution","is_error":true,"result":"Something exploded mid-turn"}`
	if got := tr.feed(rec, rec, line, false); got != outcomeContinue {
		t.Fatalf("feed(error result) = %v, want outcomeContinue", got)
	}

	body := rec.Body.String()
	if !strings.Contains(body, "Something exploded mid-turn") {
		t.Fatalf("error text was dropped; SSE output:\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("missing finish chunk with finish_reason=stop; SSE output:\n%s", body)
	}
	// The error delta must precede the finish chunk.
	if strings.Index(body, "Something exploded mid-turn") > strings.Index(body, `"finish_reason":"stop"`) {
		t.Fatalf("error text emitted after finish chunk; SSE output:\n%s", body)
	}
	if !tr.sawResult {
		t.Fatal("sawResult not set by error result")
	}
}

// TestErrorResultSubtypeOnly: some CLI versions flag failure only through
// subtype=error_* (no is_error) — the prefix check must still catch it.
func TestErrorResultSubtypeOnly(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-err2", 1700000000, "haiku", "", identityMeter{}, "")

	line := `{"type":"result","subtype":"error_max_turns","result":"Reached max turns"}`
	tr.feed(rec, rec, line, false)

	body := rec.Body.String()
	if !strings.Contains(body, "Reached max turns") {
		t.Fatalf("subtype-only error text was dropped; SSE output:\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("missing finish chunk; SSE output:\n%s", body)
	}
}

// TestErrorResultAfterStreamedDeltas: once real deltas streamed, the error
// Result text is not re-emitted (the user already saw partial output; the
// tail explanation would duplicate/confuse), but the finish chunk still goes
// out and the error is only logged.
func TestErrorResultAfterStreamedDeltas(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-err3", 1700000000, "haiku", "", identityMeter{}, "")

	delta := `{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial answer"}}}`
	tr.feed(rec, rec, delta, false)
	line := `{"type":"result","subtype":"error_during_execution","is_error":true,"result":"boom"}`
	tr.feed(rec, rec, line, false)

	body := rec.Body.String()
	if !strings.Contains(body, "boom") || !strings.Contains(body, `"x_relay_error":true`) {
		t.Fatalf("error after partial output must remain visible; SSE output:\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("missing finish chunk; SSE output:\n%s", body)
	}
}

// TestSuccessResultUnchanged: a normal success result must not emit its
// Result text (that is the already-streamed final answer, re-emitting would
// duplicate it) — only the finish chunk.
func TestSuccessResultUnchanged(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-ok", 1700000000, "haiku", "", identityMeter{}, "")

	line := `{"type":"result","subtype":"success","result":"final answer text"}`
	tr.feed(rec, rec, line, false)

	body := rec.Body.String()
	if strings.Contains(body, "final answer text") {
		t.Fatalf("success result text should not be emitted; SSE output:\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("missing finish chunk; SSE output:\n%s", body)
	}
}

// TestInitReportsPlatformMCPStatus: the init line tells the platform which of
// its MCP servers connected; the bot's own servers are left out.
func TestInitReportsPlatformMCPStatus(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-mcp", 1700000000, "requested", "", identityMeter{}, "")
	tr.feed(rec, rec, `{"type":"system","subtype":"init","mcp_servers":[{"name":"coreman_feishu_personal","status":"failed","source":"dynamic"},{"name":"system_demo","status":"connected"},{"name":"own","status":"failed"}]}`, false)
	want := `data: {"choices":[],"x_runtime":{"mcp_servers":[{"name":"coreman_feishu_personal","status":"failed"},{"name":"system_demo","status":"connected"}]}}` + "\n\n"
	if got := rec.Body.String(); got != want {
		t.Fatalf("frame = %q, want %q", got, want)
	}
	rec = httptest.NewRecorder()
	tr.feed(rec, rec, `{"type":"system","subtype":"init","mcp_servers":[{"name":"own","status":"failed"}]}`, false)
	if got := rec.Body.String(); got != "" {
		t.Fatalf("unexpected frame %q", got)
	}
}
