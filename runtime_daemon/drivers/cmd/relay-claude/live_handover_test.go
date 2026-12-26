package main

import (
	"bytes"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// handoverRecorder runs onBackground right after the background frame went out.
type handoverRecorder struct {
	*httptest.ResponseRecorder
	onBackground func()
}

func (h *handoverRecorder) Write(b []byte) (int, error) {
	n, err := h.ResponseRecorder.Write(b)
	if bytes.Contains(b, []byte(`"background":`)) {
		h.onBackground()
	}
	return n, err
}

// A task that ends between the background frame and the start of the background
// phase must not be shown as running until some other task changes.
func TestTaskEndingDuringTheHandoverIsReported(t *testing.T) {
	const sid = "sess-handover"
	e := newLiveEnv(t)
	rec := &handoverRecorder{ResponseRecorder: httptest.NewRecorder()}
	rec.onBackground = func() {
		steerTurns.Lock()
		p := steerTurns.m[sid].current()
		steerTurns.Unlock()
		e.touch("complete_t1")
		// The next result line comes after everything the CLI says about t1.
		waitFor(t, "the end of t1", func() bool {
			p.mu.Lock()
			defer p.mu.Unlock()
			return len(p.decisions) > 0
		})
	}
	body := chatBody(sid, "u1", "spawn work", deadlineIn(time.Hour), nil)
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(body)))
	if strings.Contains(rec.Body.String(), `"status":"completed"`) {
		t.Fatalf("t1 ended before the background frame:\n%s", rec.Body.String())
	}
	waitFor(t, "a task list with t1 completed", liveBacklogHas(sid, `"status":"completed"`))
}
