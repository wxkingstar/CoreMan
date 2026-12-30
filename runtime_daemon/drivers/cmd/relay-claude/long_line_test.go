package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/sessions"
)

// A CLI that writes a line before its answer; the line is a user message
// echoed with its image.
func claudeWithLine(t *testing.T, bytes int) {
	t.Helper()
	writeFakeClaude(t, fmt.Sprintf(`echo '{"type":"system","subtype":"init"}'
printf '{"type":"user","isReplay":true,"message":{"role":"user","content":"'
head -c %d /dev/zero
echo '"}}'
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"I see the picture"}]}}'
echo '{"type":"result","subtype":"success","result":"I see the picture"}'
`, bytes))
	old := sessionStore
	sessionStore = sessions.New(t.TempDir())
	t.Cleanup(func() { sessionStore = old })
}

type claudeHandler func(w http.ResponseWriter, r *http.Request)

func lineHandlers() map[string]claudeHandler {
	args := []string{"--model", "m"}
	return map[string]claudeHandler{
		"stream": func(w http.ResponseWriter, r *http.Request) {
			handleStreamResponse(w, r, args, "hi", "c", 1, "m", false, "", nil, "", 0)
		},
		"stream with tools": func(w http.ResponseWriter, r *http.Request) {
			handleBufferedStreamResponse(w, r, args, "hi", "c", 1, "m", false, "", nil, "", 0)
		},
		"no stream": func(w http.ResponseWriter, r *http.Request) {
			handleNonStreamResponse(w, r, args, "hi", "c", 1, "m", false, "", nil, "", 0)
		},
	}
}

func answerInTime(t *testing.T, handle claudeHandler) string {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	rec := httptest.NewRecorder()
	done := make(chan struct{})
	go func() {
		defer close(done)
		handle(rec, httptest.NewRequest("POST", "/", nil).WithContext(ctx))
	}()
	select {
	case <-done:
	case <-time.After(25 * time.Second):
		t.Fatal("the turn hangs")
	}
	if ctx.Err() != nil {
		t.Fatal("the turn did not end by itself")
	}
	return rec.Body.String()
}

func TestEchoOfALargeImageDoesNotEndTheTurn(t *testing.T) {
	claudeWithLine(t, 9<<20)
	for name, handle := range lineHandlers() {
		t.Run(name, func(t *testing.T) {
			if body := answerInTime(t, handle); !strings.Contains(body, "I see the picture") || strings.Contains(body, "x_relay_error") {
				t.Fatalf("%.500s", body)
			}
		})
	}
}

func TestUnreadableLineFailsTheTurnWithTheReason(t *testing.T) {
	claudeWithLine(t, 65<<20)
	for name, handle := range lineHandlers() {
		t.Run(name, func(t *testing.T) {
			if body := answerInTime(t, handle); !strings.Contains(body, "a line of its output was over 64 MB") {
				t.Fatalf("%.500s", body)
			}
		})
	}
}
