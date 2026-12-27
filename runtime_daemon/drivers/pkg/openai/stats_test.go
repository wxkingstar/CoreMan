package openai

import (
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
	go lockedCall(call, done)
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
		select {
		case <-done:
			return done
		default:
		}
		stacks := make([]byte, 1<<20)
		for _, stack := range strings.Split(string(stacks[:runtime.Stack(stacks, true)]), "\n\n") {
			if strings.Contains(stack, ".lockedCall(") && strings.Contains(stack, "sync.(*Mutex).lockSlow") {
				return done
			}
		}
	}
	// Not fatal: the test holds the lock and must let go of it first.
	t.Error("the call neither waits for the lock nor ends")
	return done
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

// Conversations finish at the same time; the usage page must count every one.
func TestTurnsEndingTogetherAreAllCounted(t *testing.T) {
	split := map[string]TokenCounts{"m": {Input: 10, Output: 5, CacheCreation: 3, CacheRead: 2, CostUSD: 1}}
	for name, c := range map[string]struct {
		record   func(*Stats)
		requests int64
	}{
		"turn":           {func(s *Stats) { s.Record("m", 10, 5, 3, 2, 1) }, 2},
		"split by model": {func(s *Stats) { s.RecordTurn("m", split) }, 2},
		"late tokens":    {func(s *Stats) { s.RecordOrphanTokens(split) }, 1},
	} {
		t.Run(name, func(t *testing.T) {
			s := NewStats()
			s.Record("m", 0, 0, 0, 0, 0)
			// Another turn is halfway through adding its own usage.
			s.mu.Lock()
			input, model := s.input, *s.perModel["m"]
			done := startAtLock(t, func() { c.record(s) })
			s.input = input + 100
			model.Input += 100
			*s.perModel["m"] = model
			s.mu.Unlock()
			finishes(t, done)

			got := s.Snapshot()
			if want := (ModelTokenStats{Requests: c.requests, Input: 110, Output: 5, CacheCreation: 3, CacheRead: 2, Total: 20, CostUSD: 1}); *got.PerModel["m"] != want {
				t.Errorf("model %+v, want %+v", *got.PerModel["m"], want)
			}
			total := ModelTokenStats{Requests: got.TotalRequests, Input: got.InputTokens, Output: got.OutputTokens, CacheCreation: got.CacheCreation, CacheRead: got.CacheRead, Total: got.TotalTokens, CostUSD: got.CostUSD}
			if want := (ModelTokenStats{Requests: c.requests, Input: 110, Output: 5, CacheCreation: 3, CacheRead: 2, Total: 120, CostUSD: 1}); total != want {
				t.Errorf("total %+v, want %+v", total, want)
			}
		})
	}
}

// The page is read while a turn is being added: the total and the rows of the
// models must still add up.
func TestUsageReadWhileATurnIsAddedIsConsistent(t *testing.T) {
	s := NewStats()
	s.Record("m", 1, 0, 0, 0, 0)
	s.mu.Lock()
	s.requests, s.input = 2, 11
	var got TokenStatsSnapshot
	done := startAtLock(t, func() { got = s.Snapshot() })
	s.perModel["m"].Requests, s.perModel["m"].Input = 2, 11
	s.mu.Unlock()
	finishes(t, done)
	// The answer is written out after the lock is gone: what ends then must
	// not get into it.
	s.Record("m", 5, 0, 0, 0, 0)
	s.Record("other", 5, 0, 0, 0, 0)
	if len(got.PerModel) != 1 {
		t.Fatalf("a later turn got into the answer: %v", got.PerModel)
	}
	if m := got.PerModel["m"]; got.TotalRequests != 2 || got.InputTokens != 11 || m.Requests != 2 || m.Input != 11 {
		t.Fatalf("total %+v, model %+v", got, m)
	}
}
