package main

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"
)

// A joined turn whose command prints nothing for minutes still sends
// something: past the read timeout the platform hangs up, and that stops the
// background tasks along with the turn.
func TestQuietJoinedTurnSendsKeepalives(t *testing.T) {
	setLiveTiming(t, &liveKeepalive, 50*time.Millisecond)
	e := newLiveEnv(t)
	e.startLiveSession("sess-quiet", deadlineIn(time.Hour))
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-quiet", "u1", "hang on", deadlineIn(time.Hour), nil))
	chat.until("reply:Human: hang on", 5*time.Second)
	chat.until(": keepalive", 3*time.Second)
	chat.until(": keepalive", 3*time.Second)
	if code := e.steer("sess-quiet", "1", "wrap up"); code != http.StatusOK {
		t.Fatalf("steer status %d", code)
	}
	if body := chat.rest(5 * time.Second); !strings.Contains(body, "absorbed:wrap up") || !strings.Contains(body, "data: [DONE]") {
		t.Fatalf("turn after the keepalives:\n%s", body)
	}
}

// The real CLI writes JSON without spaces, and its stream events take a
// shortcut past the parsing. Each of the three ways out of a process carries
// their text.
func TestCompactStreamEventsAreForwarded(t *testing.T) {
	e := newLiveEnv(t)
	installLiveCLI(t, compactLiveClaude(t))
	if body := e.startLiveSession("sess-compact", deadlineIn(time.Hour)); !strings.Contains(body, "reply:Human: spawn work") || !strings.Contains(body, "data: [DONE]") {
		t.Fatalf("first turn:\n%s", body)
	}
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-compact"}`))
	// Only stream events take the shortcut: the task events are still read.
	attach.until(`"background_tasks":[{"id":"t1"`, 5*time.Second)
	e.touch("complete_t1")
	if got := attach.until(`"turn_end"`, 5*time.Second); !strings.Contains(got, "done t1 BG-OK") {
		t.Fatalf("continued turn:\n%s", got)
	}
	// Each delta goes out when it is written, not with the end of the turn.
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-compact", "u1", "hang on", deadlineIn(time.Hour), nil))
	chat.until("reply:Human: hang on", 5*time.Second)
	e.steer("sess-compact", "1", "wrap up")
	if body := chat.rest(5 * time.Second); !strings.Contains(body, "absorbed:wrap up") {
		t.Fatalf("joined turn:\n%s", body)
	}
}

// The platform's watcher reconnects (a release, a restarted worker). What the
// background tasks bring in meanwhile is kept for the next one.
func TestOutputWhileTheWatcherIsAwayIsReplayed(t *testing.T) {
	e := newLiveEnv(t)
	requests := countLiveRequests(e)
	e.startLiveSession("sess-away", deadlineIn(time.Hour))
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	gone := e.stream(ctx, "/live/attach", []byte(`{"session_id":"sess-away"}`))
	gone.until(`"background_tasks"`, 5*time.Second)
	leave()
	waitFor(t, "the watcher to be gone", func() bool { return requests.left.Load() == requests.entered.Load() })

	e.touch("complete_t1")
	waitFor(t, "the continued turn to be kept", liveBacklogHas("sess-away", `"turn_end"`))
	again := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-away"}`))
	if got := again.until(`"turn_end"`, 3*time.Second); !strings.Contains(got, "done t1 BG-OK") {
		t.Fatalf("replayed to the next watcher:\n%s", got)
	}
}

// A watcher that stopped reading does not hold up the session: its stream is
// ended, and the frames it did not take wait for the next one.
func TestSlowWatcherIsDroppedWithoutLosingFrames(t *testing.T) {
	s := &liveSession{id: "sess-slow", p: &claudeProc{tasks: newBGTracker()}}
	slow := s.newAttach()
	want := cap(slow.frames) + 5
	sent := make(chan struct{})
	go func() {
		defer close(sent)
		for i := range want {
			s.sendAttach([]byte(fmt.Sprintf("content-%d", i)), false)
		}
	}()
	select {
	case <-sent:
	case <-time.After(5 * time.Second):
		t.Fatal("a watcher that does not read blocks the session")
	}

	var got []string
	read := func(sub *attachSub) (ended bool) {
		for {
			select {
			case b, ok := <-sub.frames:
				if !ok {
					return true
				}
				if strings.HasPrefix(string(b), "content-") {
					got = append(got, string(b))
				}
			default:
				return false
			}
		}
	}
	if !read(slow) {
		t.Fatal("the slow watcher's stream is still open: it would never attach again")
	}
	next := s.newAttach()
	// The slow one's request only ends now; that is not the next one's end.
	s.detach(slow)
	s.sendAttach([]byte(fmt.Sprintf("content-%d", want)), false)
	want++
	if read(next) {
		t.Fatal("the next watcher's stream ended")
	}
	if len(got) != want {
		t.Fatalf("the next watcher brought it to %d of %d frames", len(got), want)
	}
	// What one watcher got is not sent again to the one after it.
	read(s.newAttach())
	if len(got) != want {
		t.Fatalf("%d of %d frames arrived", len(got), want)
	}
	for i, frame := range got {
		if frame != fmt.Sprintf("content-%d", i) {
			t.Fatalf("frame %d = %s", i, frame)
		}
	}
}

// Task changes that come within liveFrameInterval go out as one frame when it
// is over, even if the CLI says nothing more: otherwise a card keeps showing a
// finished task as running.
func TestHeldBackTaskChangeIsSentWithoutFurtherOutput(t *testing.T) {
	e := newScriptedEnv(t)
	liveFrameInterval = 400 * time.Millisecond // newLiveEnv restores it
	sayLive(e, saidInit, saidText, saidTaskStarted("t1"))
	first := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-tasks", "u1", "work", deadlineIn(time.Hour), nil))
	first.until(`"background_tasks":[{"id":"t1"`, 5*time.Second)
	sayLive(e, saidTaskStarted("t2"))
	first.until(`{"id":"t2","description":"task t2","kind":"bash","status":"running"`, 5*time.Second)
	sayLive(e, saidResult)
	first.rest(5 * time.Second)

	// In the background phase the watcher and a joined chat both get it.
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-tasks"}`))
	joined := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-tasks", "u1", "how far", deadlineIn(time.Hour), nil))
	joined.until(`"live_joined"`, 5*time.Second)
	sayLive(e, saidTaskStatus("t1", "completed"))
	attach.until(`"id":"t1","description":"task t1","kind":"bash","status":"completed"`, 5*time.Second)
	sayLive(e, saidTaskStatus("t2", "failed"))
	for _, s := range []*sseStream{attach, joined} {
		s.until(`"id":"t2","description":"task t2","kind":"bash","status":"failed"`, 5*time.Second)
	}
}

func TestTaskChangesAreHeldBackForTheInterval(t *testing.T) {
	setLiveTiming(t, &liveFrameInterval, time.Hour)
	tracker := newBGTracker()
	frames := newTaskFrames(tracker)
	defer frames.stop()
	tracker.observe([]byte(saidTaskStarted("t1")))
	if b := frames.poll(false); !strings.Contains(string(b), `"id":"t1"`) {
		t.Fatalf("first change: %q", b)
	}
	if b := frames.poll(false); b != nil {
		t.Fatalf("frame without a change: %s", b)
	}
	tracker.observe([]byte(saidTaskStarted("t2")))
	tracker.observe([]byte(saidTaskStatus("t1", "completed")))
	if b := frames.poll(false); b != nil {
		t.Fatalf("a second frame within the interval: %s", b)
	}
	if frames.due() == nil {
		t.Fatal("nothing will send the held-back change")
	}
	liveFrameInterval = 0
	if b := string(frames.poll(true)); !strings.Contains(b, `"status":"completed"`) || !strings.Contains(b, `"id":"t2"`) {
		t.Fatalf("held-back frame: %q", b)
	}
}

// A background task that failed is shown as failed and no longer counts as
// running, whichever event says so.
func TestFailedTaskIsShownAsFailed(t *testing.T) {
	for _, tc := range []struct{ name, event string }{
		{"update failed", `{"type":"system","subtype":"task_updated","task_id":"t1","patch":{"status":"failed","end_time":1500000}}`},
		{"notification failed", `{"type":"system","subtype":"task_notification","task_id":"t1","status":"failed"}`},
		{"notification error", `{"type":"system","subtype":"task_notification","task_id":"t1","status":"error"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr := newBGTracker()
			tr.now = func() time.Time { return time.Unix(1500, 0) }
			tr.observe([]byte(saidTaskStarted("t1")))
			if !tr.observe([]byte(tc.event)) {
				t.Fatal("the failure changed nothing")
			}
			// The CLI drops the task from its list afterwards.
			tr.observe([]byte(`{"type":"system","subtype":"background_tasks_changed","tasks":[]}`))
			tasks, _ := tr.snapshot()
			if len(tasks) != 1 || tasks[0].Status != "failed" || tasks[0].EndedAt == nil || *tasks[0].EndedAt != 1500 {
				t.Fatalf("tasks = %+v", tasks)
			}
			if got := tr.running(); len(got) != 0 {
				t.Fatalf("running = %v", got)
			}
		})
	}
}

// A task can leave the CLI's list without a notification. It is over then; if
// it stayed running, the phase would last until its deadline.
func TestTaskThatLeftTheListIsOver(t *testing.T) {
	tr := newBGTracker()
	now := int64(1000)
	tr.now = func() time.Time { return time.Unix(now, 0) }
	tr.observe([]byte(saidTaskStarted("t1")))
	tr.observe([]byte(saidTaskStarted("t2")))
	now = 2000
	if !tr.observe([]byte(`{"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"t2","task_type":"local_bash"}]}`)) {
		t.Fatal("no change reported: the platform would not hear of it")
	}
	tasks, _ := tr.snapshot()
	if len(tasks) != 2 || tasks[0].Status != "completed" || tasks[0].EndedAt == nil || *tasks[0].EndedAt != 2000 {
		t.Fatalf("tasks = %+v", tasks)
	}
	if tasks[1].Status != "running" || tasks[1].EndedAt != nil {
		t.Fatalf("the listed task = %+v", tasks[1])
	}
	if got := tr.running(); len(got) != 1 || got[0] != "t2" {
		t.Fatalf("running = %v", got)
	}
}
