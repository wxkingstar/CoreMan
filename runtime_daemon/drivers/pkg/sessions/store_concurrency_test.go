package sessions

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// startAtLock starts call while the test holds a lock call needs, and returns
// once it waits for that lock. A call that takes no lock has ended by then.
func startAtLock(t *testing.T, call func()) (done chan struct{}) {
	t.Helper()
	done = make(chan struct{})
	before := waitingCalls()
	go lockedCall(call, done)
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
		select {
		case <-done:
			return done
		default:
		}
		if waitingCalls() > before {
			return done
		}
	}
	// Not fatal: the test holds the lock and must let go of it first.
	t.Error("the call neither waits for the lock nor ends")
	return done
}

func waitingCalls() (n int) {
	stacks := make([]byte, 1<<20)
	for _, stack := range strings.Split(string(stacks[:runtime.Stack(stacks, true)]), "\n\n") {
		if strings.Contains(stack, ".lockedCall(") &&
			(strings.Contains(stack, "sync.(*Mutex).lockSlow") || strings.Contains(stack, "sync.(*RWMutex).")) {
			n++
		}
	}
	return n
}

func lockedCall(call func(), done chan struct{}) {
	defer close(done)
	call()
}

func finishes(t *testing.T, done chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the call did not go on")
	}
}

func note(text string) Event {
	data, _ := json.Marshal(text)
	return Event{Type: "note", Data: data}
}

// The viewer and the first message of a session arrive together. Each with an
// entry of its own, the viewer would never show what is said.
func TestSessionOpenedByTwoIsOneEntry(t *testing.T) {
	s := New(t.TempDir())
	// Let go together, both find no session before either can add one.
	s.mu.Lock()
	var viewer, turn *Entry
	viewing := startAtLock(t, func() { viewer = s.GetOrCreate("s") })
	running := startAtLock(t, func() { turn = s.GetOrCreate("s") })
	s.mu.Unlock()
	finishes(t, viewing)
	finishes(t, running)
	if viewer != turn || turn != s.Get("s") {
		t.Fatal("the viewer watches an entry the turn does not write to")
	}
}

// While others look sessions up, none is added or removed.
func TestSessionsChangeOnlyWhileNobodyReads(t *testing.T) {
	s := New(t.TempDir())
	old := s.GetOrCreate("old")
	log := filepath.Join(s.Dir, "old.jsonl")
	if err := os.Chtimes(log, aged(), aged()); err != nil {
		t.Fatal(err)
	}

	s.mu.RLock()
	opening := startAtLock(t, func() { s.GetOrCreate("new") })
	if s.sessions["new"] != nil {
		t.Error("a session was added while the sessions were read")
	}
	s.mu.RUnlock()
	finishes(t, opening)

	s.mu.RLock()
	cleaning := startAtLock(t, func() { s.cleanupOldSessions(72 * time.Hour) })
	if s.sessions["old"] != old {
		t.Error("a session was removed while the sessions were read")
	}
	s.mu.RUnlock()
	finishes(t, cleaning)
	if s.Get("old") != nil || s.Get("new") == nil {
		t.Fatal("the cleanup removes the old session only")
	}
}

// A message that comes back to a session just being cleaned up starts a new
// record; written to the removed one it would be lost.
func TestSessionReopenedDuringCleanupKeepsItsMessages(t *testing.T) {
	s := New(t.TempDir())
	old := s.GetOrCreate("back")
	s.mu.Lock()
	var entry *Entry
	opening := startAtLock(t, func() { entry = s.GetOrCreate("back") })
	old.mu.Lock()
	old.closed = true
	old.logFile.Close()
	old.logFile = nil
	old.mu.Unlock()
	delete(s.sessions, "back")
	s.mu.Unlock()
	finishes(t, opening)
	entry.Append(note("still here"))
	data, _ := os.ReadFile(filepath.Join(s.Dir, "back.jsonl"))
	if !strings.Contains(string(data), "still here") {
		t.Fatalf("log: %q", data)
	}
}

// The viewer asks for a session while its first message is being opened.
func TestLookupWaitsForTheSessionBeingOpened(t *testing.T) {
	s := New(t.TempDir())
	s.mu.Lock()
	var got *Entry
	looking := startAtLock(t, func() { got = s.Get("s") })
	opened := &Entry{}
	s.sessions["s"] = opened
	s.mu.Unlock()
	finishes(t, looking)
	if got != opened {
		t.Fatal("the session was not found")
	}
}

// An event written while someone opens the view is in the history or comes
// live, never neither.
func TestViewOpenedDuringAnEventMissesNothing(t *testing.T) {
	entry := New(t.TempDir()).GetOrCreate("s")
	entry.mu.Lock()
	var history, events []Event
	var cancel func()
	opening := startAtLock(t, func() { history, _, cancel = entry.Subscribe() })
	reading := startAtLock(t, func() { events = entry.Events() })
	entry.events = append(entry.events, note("first"))
	entry.mu.Unlock()
	finishes(t, opening)
	finishes(t, reading)
	if len(history) != 1 || len(events) != 1 {
		t.Fatalf("history=%v events=%v", history, events)
	}

	entry.mu.Lock()
	closing := startAtLock(t, cancel)
	if len(entry.subscribers) != 1 {
		t.Error("a viewer left the list while an event was handed out")
	}
	entry.mu.Unlock()
	finishes(t, closing)
	if len(entry.subscribers) != 0 {
		t.Fatal("the closed view still gets events")
	}
}

// Two writers of one session: both events are kept.
func TestEventsWrittenTogetherAreAllKept(t *testing.T) {
	entry := New(t.TempDir()).GetOrCreate("s")
	entry.mu.Lock()
	before := entry.events
	writing := startAtLock(t, func() { entry.Append(note("second")) })
	entry.events = append(before, note("first"))
	entry.mu.Unlock()
	finishes(t, writing)
	if got := entry.Events(); len(got) != 2 || string(got[1].Data) != `"second"` {
		t.Fatalf("events=%v", got)
	}
}

// The cleanup lets an event that is being written finish first.
func TestCleanupWaitsForTheEventBeingWritten(t *testing.T) {
	s := New(t.TempDir())
	entry := s.GetOrCreate("old")
	if err := os.Chtimes(filepath.Join(s.Dir, "old.jsonl"), aged(), aged()); err != nil {
		t.Fatal(err)
	}
	log := entry.logFile
	entry.mu.Lock()
	cleaning := startAtLock(t, func() { s.cleanupOldSessions(72 * time.Hour) })
	if entry.closed || entry.logFile == nil {
		t.Error("the log was closed under the writer")
	}
	entry.mu.Unlock()
	finishes(t, cleaning)
	if !entry.closed {
		t.Fatal("the old session was not cleaned up")
	}
	if _, err := log.Write(nil); !errors.Is(err, os.ErrClosed) {
		t.Fatalf("the log of the removed session stays open: %v", err)
	}
}

// A viewer that stopped reading must not hold up the turn it watches.
func TestStuckViewerDoesNotHoldUpTheTurn(t *testing.T) {
	entry := New(t.TempDir()).GetOrCreate("s")
	_, stuck, cancel := entry.Subscribe()
	defer cancel()
	n := cap(stuck) + 1
	written := make(chan struct{})
	go lockedCall(func() {
		for range n {
			entry.Append(note("more"))
		}
	}, written)
	finishes(t, written)
	if got := len(entry.Events()); got != n {
		t.Fatalf("%d of %d events kept", got, n)
	}
}
