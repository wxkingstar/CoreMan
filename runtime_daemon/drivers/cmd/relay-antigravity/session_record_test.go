package main

import (
	"strings"
	"testing"
)

// The session viewer has to show why a turn failed, as the user was told.
func TestSessionRecordKeepsTheFailure(t *testing.T) {
	for _, stream := range []bool{true, false} {
		newFake(t, "auth")
		rec := post(t, map[string]any{"stream": stream, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
		events := sessionStore.Get("s1").Events()
		if len(events) != 3 || events[1].Type != "error" || !strings.Contains(string(events[1].Data), "Authentication") && !strings.Contains(string(events[1].Data), "logged in") || events[2].Type != "response_done" {
			t.Fatalf("stream=%v: %+v\n%s", stream, events, rec.Body)
		}
	}
}

func TestCutToolOutputStaysReadable(t *testing.T) {
	newFake(t, "ok")
	changeAgy(t, `rawOutput={"output": "a.txt\n", "exit_code": 0}`, `rawOutput={"output": "改" * 40000, "exit_code": 0}`)
	rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	if s := summarize(t, rec.Body.String()); strings.Contains(s.thinking, "\ufffd") || !strings.Contains(s.thinking, "改...") {
		t.Fatalf("%q", s.thinking[max(0, len(s.thinking)-60):])
	}
}
