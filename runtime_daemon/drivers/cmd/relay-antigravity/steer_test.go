package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// liveRecorder is a ResponseRecorder that may be read while it is written.
type liveRecorder struct {
	mu sync.Mutex
	*httptest.ResponseRecorder
}

func (r *liveRecorder) Write(b []byte) (int, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.ResponseRecorder.Write(b)
}

func (r *liveRecorder) Flush() {}

func (r *liveRecorder) body() string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.Body.String()
}

func postSteer(id, text string) int {
	return postSteerBody(map[string]any{"session_id": "s1", "steer_id": id, "text": text})
}

func postSteerBody(body map[string]any) int {
	data, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	steerHandler(rec, httptest.NewRequest("POST", "/steer", bytes.NewReader(data)))
	return rec.Code
}

// startTurn runs a streamed turn until its first text is out.
func startTurn(t *testing.T, until string) (rec *liveRecorder, cancel context.CancelFunc, wait func()) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	data, _ := json.Marshal(map[string]any{"stream": true, "stream_options": map[string]bool{"include_usage": true}, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	rec = &liveRecorder{ResponseRecorder: httptest.NewRecorder()}
	done := make(chan struct{})
	go func() {
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(data)).WithContext(ctx))
		close(done)
	}()
	wait = func() {
		t.Helper()
		select {
		case <-done:
		case <-time.After(15 * time.Second):
			t.Fatalf("the turn did not end: %s", rec.body())
		}
	}
	t.Cleanup(func() { cancel(); wait() })
	for end := time.Now().Add(10 * time.Second); !strings.Contains(rec.body(), until); time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("no %q in %s", until, rec.body())
		}
	}
	return rec, cancel, wait
}

// answer is the text of a stream with a <id> mark where a message was read.
func answer(t *testing.T, body string) string {
	t.Helper()
	out := ""
	for _, line := range strings.Split(body, "\n") {
		if !strings.HasPrefix(line, "data: {") {
			continue
		}
		var frame struct {
			openai.ChatCompletionResponse
			Runtime struct {
				Steered string `json:"steered"`
			} `json:"x_runtime"`
		}
		if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &frame); err != nil {
			t.Fatal(err)
		}
		if frame.Runtime.Steered != "" {
			out += "<" + frame.Runtime.Steered + ">"
		}
		for _, c := range frame.Choices {
			if c.Delta != nil {
				out += c.Delta.ContentString()
			}
		}
	}
	return out
}

func TestAMessageAddedDuringAToolIsReadAfterIt(t *testing.T) {
	f := newFake(t, "steer-tool")
	rec, _, wait := startTurn(t, "run_command")
	if code := postSteer("7", "use B"); code != 200 {
		t.Fatalf("steer = %d", code)
	}
	wait()
	if got := answer(t, rec.body()); got != "first<7>\n\nsecond" {
		t.Fatalf("answer=%q", got)
	}
	prompts := f.params("session/prompt")
	if len(prompts) != 2 || prompts[1]["prompt"].([]any)[0].(map[string]any)["text"] != "use B" {
		t.Fatalf("prompts=%v", prompts)
	}
	s := summarize(t, rec.body())
	if s.finish != "stop" || strings.Count(rec.body(), `"finish_reason":"stop"`) != 1 {
		t.Fatalf("one turn has one end: %s", rec.body())
	}
	if s.usage == nil || s.usage.PromptTokens != 107 || s.usage.CompletionTokens != 2 {
		t.Fatalf("the usage of both prompts adds up, got %+v", s.usage)
	}
	if code := postSteer("8", "too late"); code != 404 {
		t.Fatalf("steer after the turn = %d", code)
	}
}

// The call that writes text does not see the message; the next one does.
func TestAMessageAddedWhileWritingIsReadByTheNextCall(t *testing.T) {
	f := newFake(t, "steer-text")
	rec, _, wait := startTurn(t, "first")
	if code := postSteerBody(map[string]any{"session_id": "s1", "steer_id": "7", "content": []map[string]any{
		{"type": "text", "text": "and a kite"},
		{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,eA=="}},
		{"type": "file_url", "file_url": map[string]string{"url": "data:text/plain;base64,aGk=", "filename": "a.txt"}},
	}}); code != 200 {
		t.Fatalf("steer = %d", code)
	}
	wait()
	if got := answer(t, rec.body()); got != "first part<7>\n\nsecond" {
		t.Fatalf("answer=%q", got)
	}
	blocks := f.params("session/prompt")[1]["prompt"].([]any)
	if len(blocks) != 2 || blocks[1].(map[string]any)["data"] != "eA==" || !strings.Contains(blocks[0].(map[string]any)["text"].(string), "[File: ") {
		t.Fatalf("blocks=%v", blocks)
	}
}

func TestStoppingLeavesAnUnreadMessageUnreported(t *testing.T) {
	f := newFake(t, "steer-stop")
	rec, cancel, wait := startTurn(t, "run_command")
	if postSteer("7", "x") != 200 || postSteer("7", "x") != 200 {
		t.Fatal("the same message is accepted again")
	}
	cancel()
	wait()
	if strings.Contains(rec.body(), "steered") {
		t.Fatalf("not read: %s", rec.body())
	}
	if len(f.params("session/prompt")) != 2 || len(f.params("session/cancel")) != 1 {
		t.Fatalf("sent once and cancelled once: %v", f.requests())
	}
}

func TestAFailedTurnDoesNotClaimTheMessageWasRead(t *testing.T) {
	newFake(t, "steer-error")
	rec, _, wait := startTurn(t, "run_command")
	if postSteer("7", "x") != 200 {
		t.Fatal("steer refused")
	}
	wait()
	s := summarize(t, rec.body())
	if s.finish != "error" || !strings.Contains(s.text, "quota exceeded") || strings.Contains(rec.body(), "steered") {
		t.Fatalf("%s", rec.body())
	}
}

func TestSteerWithoutATurn(t *testing.T) {
	if code := postSteer("7", "x"); code != 404 {
		t.Fatalf("code=%d", code)
	}
	if code := postSteer("7", ""); code != 400 {
		t.Fatalf("code=%d", code)
	}
}
