package main

import (
	"context"
	"strings"
	"testing"
	"time"
)

// A message sent while background tasks still run joins their process and has a
// stream of its own. The daemon and the platform give a stream up after 120
// silent seconds, so its long commands need keepalives as well.
func TestQuietMessageDuringBackgroundTasksKeepsTheStreamAlive(t *testing.T) {
	old := liveKeepalive
	if old > time.Minute {
		t.Errorf("a keepalive every %s, the turn is given up after 120s", old)
	}
	e := newLiveEnv(t)
	liveKeepalive = 30 * time.Millisecond
	t.Cleanup(func() { liveKeepalive = old })
	e.startLiveSession("sess-quiet", deadlineIn(time.Hour))

	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-quiet", "u1", "busy build", deadlineIn(time.Hour), map[string]any{"live_join": true}))
	chat.until("busy build", 5*time.Second)
	chat.until(": keepalive", 5*time.Second) // the command says nothing until "go"
	e.touch("go")
	if end := chat.rest(5 * time.Second); !strings.Contains(end, `"finish_reason":"stop"`) || !strings.HasSuffix(end, "data: [DONE]") {
		t.Fatalf("end of the turn:\n%s", end)
	}
	if e.launches() != 1 {
		t.Fatal("the message did not join the running process")
	}
}
