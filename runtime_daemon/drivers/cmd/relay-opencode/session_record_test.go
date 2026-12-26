package main

import (
	"net/http/httptest"
	"strings"
	"testing"
)

// The session viewer has to show why a turn failed, as the user was told.
func TestSessionRecordKeepsTheFailure(t *testing.T) {
	for name, tc := range map[string]struct{ script, shown string }{
		"failed turn": {`echo '{"type":"error","sessionID":"ses_a","error":{"name":"APIError","data":{"message":"usage limit reached"}}}'`, "usage limit reached"},
		"cut off":     {`echo '{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}'`, "incomplete_result"},
		"no output":   {"exit 1", "opencode produced no output"},
	} {
		for _, stream := range []bool{true, false} {
			t.Run(name, func(t *testing.T) {
				withSessionState(t)
				fakeOpencode(t, tc.script+"\n")
				rec := httptest.NewRecorder()
				if stream {
					handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", false, "", nil, "s", nil)
				} else {
					handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", "", nil, "s", nil)
				}
				if !strings.Contains(rec.Body.String(), tc.shown) {
					t.Fatal(rec.Body.String())
				}
				entry := sessionStore.Get("s")
				if entry == nil {
					t.Fatal("nothing was recorded")
				}
				events := entry.Events()
				if len(events) != 2 || events[0].Type != "error" || !strings.Contains(string(events[0].Data), tc.shown) || events[1].Type != "response_done" {
					t.Fatalf("stream=%v: %+v", stream, events)
				}
			})
		}
	}
}
