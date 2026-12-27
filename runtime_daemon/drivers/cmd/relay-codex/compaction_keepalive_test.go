package main

import (
	"context"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

// platformSilence is how long the platform waits for the next byte before it
// gives the turn up (read_timeout in coreman/core/relay/client.py).
const platformSilence = 120 * time.Second

// keepaliveRecorder reports every keepalive and remembers the longest silence.
// Only what was flushed has left the driver.
type keepaliveRecorder struct {
	*httptest.ResponseRecorder
	keepalive chan struct{}
	pending   int // keepalives written but not flushed
	last      time.Time
	silence   time.Duration
}

func (r *keepaliveRecorder) Write(p []byte) (int, error) {
	if strings.HasPrefix(string(p), ": keepalive") {
		r.pending++
	}
	return r.ResponseRecorder.Write(p)
}

func (r *keepaliveRecorder) Flush() {
	r.silence = max(r.silence, time.Since(r.last))
	r.last = time.Now()
	for ; r.pending > 0; r.pending-- {
		r.keepalive <- struct{}{}
	}
	r.ResponseRecorder.Flush()
}

// Compacting a long thread takes minutes in which codex says nothing. The
// platform would take that for a dead connection and the user would send the
// message again.
func TestStreamStaysAliveWhileAThreadIsCompacted(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, appServerStub(resumeAs("t-alive"), answerOn("t-alive", "the answer")))
	rollout := writeContextRollout(t, "t-alive", 400000, 475000)
	input := buildCodexInput(appRequest("s"), "m", "t-alive", "")
	old := runCompaction
	t.Cleanup(func() { runCompaction = old })

	onTestClock(t, func(t *testing.T) {
		rec := &keepaliveRecorder{ResponseRecorder: httptest.NewRecorder(), keepalive: make(chan struct{}, 64), last: time.Now()}
		seen := 0
		runCompaction = func(context.Context, string, string, string, string, string) error {
			giveUp := time.After(platformSilence)
		wait:
			for ; seen < keepalivesToSee; seen++ {
				select {
				case <-rec.keepalive:
				case <-giveUp:
					break wait
				}
			}
			// Compacted: nothing is left to do after the turn.
			compacted := `{"payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":80000},"model_context_window":475000}}}` + "\n"
			return os.WriteFile(rollout, []byte(compacted), 0600)
		}
		handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "m", false, dir, nil, "s", nil)
		body := rec.Body.String()
		if seen != keepalivesToSee || rec.silence >= platformSilence/2 {
			t.Errorf("%d keepalives, %s without a byte; the platform gives up after %s", seen, rec.silence, platformSilence)
		}
		notice, alive, answer := strings.Index(body, "正在压缩上下文"), strings.Index(body, ": keepalive\n\n"), strings.Index(body, "the answer")
		if notice < 0 || alive < notice || answer < alive || !strings.Contains(body, `"finish_reason":"stop"`) {
			t.Errorf("want the notice, keepalives and the answer:\n%s", body)
		}
	})
}
