package main

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// Every tool call ends a step of its own; the answer comes in a later step.
const diedAfterTool = `/bin/cat >/dev/null
cat <<'FRAMES'
{"type":"step_start","sessionID":"ses_t","part":{"type":"step-start"}}
{"type":"text","sessionID":"ses_t","part":{"type":"text","text":"Let me look."}}
{"type":"tool_use","sessionID":"ses_t","part":{"type":"tool","tool":"bash","callID":"call_1","state":{"status":"completed","input":{"command":"ls"},"output":"a.txt\n"}}}
{"type":"step_finish","sessionID":"ses_t","part":{"reason":"tool-calls","type":"step-finish","tokens":{"input":30,"output":3,"cache":{}}}}
FRAMES
`

// opencode dying between a tool call and the answer must not pass for a
// finished turn, however it exits.
func TestExitAfterAToolCallIsIncomplete(t *testing.T) {
	for name, exit := range map[string]string{"crash": "exit 3\n", "quiet exit": "exit 0\n"} {
		t.Run(name, func(t *testing.T) {
			fakeOpencode(t, diedAfterTool+exit)
			withSessionState(t)
			rec := httptest.NewRecorder()
			handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", false, "", nil, "s", nil)
			body := rec.Body.String()
			if !strings.Contains(body, "Let me look.") || !strings.Contains(body, "incomplete_result") {
				t.Fatalf("the user is not told that the answer broke off:\n%s", body)
			}
			if !strings.Contains(body, `"finish_reason":"error"`) || strings.Contains(body, `"finish_reason":"stop"`) {
				t.Fatalf("reported as a finished turn:\n%s", body)
			}

			rec = httptest.NewRecorder()
			handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", "", nil, "s", nil)
			if rec.Code != http.StatusInternalServerError || !strings.Contains(rec.Body.String(), "incomplete_result") {
				t.Fatalf("non-streaming: %d %s", rec.Code, rec.Body)
			}
		})
	}
}
