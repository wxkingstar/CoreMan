package sessions

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func waitUntilTrue(t *testing.T, what string, cond func() bool) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
		if cond() {
			return
		}
	}
	t.Fatalf("timed out waiting for %s", what)
}

// watchSession opens the event stream the platform's session view reads and
// hands on its non-empty lines.
func watchSession(t *testing.T, s *Store, id string) (lines <-chan string, leave func()) {
	t.Helper()
	srv := httptest.NewServer(s.PageHandler())
	t.Cleanup(srv.Close)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, srv.URL+"/session/"+id+"/events", nil)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resp.Body.Close() })
	if ct := resp.Header.Get("Content-Type"); resp.StatusCode != http.StatusOK || ct != "text/event-stream" {
		t.Fatalf("status %d, Content-Type %q", resp.StatusCode, ct)
	}
	out := make(chan string, 64)
	go func() {
		defer close(out)
		for sc := bufio.NewScanner(resp.Body); sc.Scan(); {
			if sc.Text() != "" {
				out <- sc.Text()
			}
		}
	}()
	return out, cancel
}

func nextLine(t *testing.T, lines <-chan string, within time.Duration) string {
	t.Helper()
	select {
	case line, ok := <-lines:
		if !ok {
			t.Fatal("the event stream ended")
		}
		return line
	case <-time.After(within):
		t.Fatalf("nothing on the event stream for %s", within)
	}
	return ""
}

// expectEvent reads one frame and checks its type and what it carries.
func expectEvent(t *testing.T, lines <-chan string, typ, carries string) {
	t.Helper()
	line := nextLine(t, lines, 5*time.Second)
	var ev Event
	if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &ev); err != nil {
		t.Fatalf("frame %q: %v", line, err)
	}
	if ev.Type != typ || !strings.Contains(string(ev.Data), carries) {
		t.Fatalf("frame = %s, want type %s carrying %q", line, typ, carries)
	}
}

func subscriberCount(e *Entry) int {
	e.mu.Lock()
	defer e.mu.Unlock()
	return len(e.subscribers)
}

// The session view has no other source: it needs the history first, renders it
// at history_end and then follows the turn.
func TestSessionViewGetsHistoryThenLiveEvents(t *testing.T) {
	dir := t.TempDir()
	before := New(dir)
	before.GetOrCreate("s1")
	before.LogDelta("s1", "first")
	before.LogToolUse("s1", "Bash", "t1", `{"command":"ls"}`)

	// The driver restarted since: the history comes back from disk.
	s := New(dir)
	lines, leave := watchSession(t, s, "s1")
	expectEvent(t, lines, "response_delta", "first")
	expectEvent(t, lines, "tool_use", "Bash")
	expectEvent(t, lines, "history_end", "")

	// Another administrator opens the same session: both follow the turn.
	other, _ := watchSession(t, s, "s1")
	expectEvent(t, other, "response_delta", "first")
	expectEvent(t, other, "tool_use", "Bash")
	expectEvent(t, other, "history_end", "")
	s.LogDelta("s1", "second")
	expectEvent(t, lines, "response_delta", "second")
	expectEvent(t, other, "response_delta", "second")
	s.LogDone("s1", nil)
	expectEvent(t, lines, "response_done", "")

	entry := s.Get("s1")
	if n := subscriberCount(entry); n != 2 {
		t.Fatalf("%d subscriber(s) while two views are open", n)
	}
	leave()
	waitUntilTrue(t, "the closed view's subscription to go", func() bool { return subscriberCount(entry) == 1 })
}

// A view opened before the session's first turn still ends its (empty) history
// and gets that turn.
func TestSessionViewOpenedBeforeTheFirstTurn(t *testing.T) {
	s := New(t.TempDir())
	lines, _ := watchSession(t, s, "new")
	expectEvent(t, lines, "history_end", "")
	s.LogDelta("new", "hello")
	expectEvent(t, lines, "response_delta", "hello")
}

// The platform drops a view that is silent for 30s, so a quiet session needs
// heartbeats. They come every 10s, which this test has to wait for.
func TestQuietSessionViewIsKeptOpen(t *testing.T) {
	t.Parallel()
	lines, _ := watchSession(t, New(t.TempDir()), "quiet")
	expectEvent(t, lines, "history_end", "")
	if line := nextLine(t, lines, 20*time.Second); !strings.HasPrefix(line, ":") {
		t.Fatalf("quiet stream sent %q, want a comment", line)
	}
}

// Sessions are removed once they are too old, again and again, not only the
// ones that are old when the driver starts.
func TestCleanupRunsOnItsOwn(t *testing.T) {
	dir := t.TempDir()
	put := func(id string, age time.Duration) string {
		path := filepath.Join(dir, id+".jsonl")
		if err := os.WriteFile(path, []byte("{}\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		stamp := time.Now().Add(-age)
		if err := os.Chtimes(path, stamp, stamp); err != nil {
			t.Fatal(err)
		}
		return path
	}
	gone := func(path string) func() bool {
		return func() bool { _, err := os.Stat(path); return os.IsNotExist(err) }
	}
	recent := put("recent", 71*time.Hour)
	first := put("first", 73*time.Hour)
	New(dir).StartCleanup(72*time.Hour, 20*time.Millisecond)
	waitUntilTrue(t, "the expired session to go", gone(first))
	waitUntilTrue(t, "the next expired session to go", gone(put("second", 73*time.Hour)))
	if gone(recent)() {
		t.Fatal("a session within its 72 hours was removed")
	}
}
