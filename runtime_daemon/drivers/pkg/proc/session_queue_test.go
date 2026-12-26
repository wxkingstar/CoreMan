package proc

import (
	"context"
	"testing"
	"time"
)

// queueSession asks for a session that is taken and returns once the request
// stands in line. The channel gets its release when its turn comes.
func queueSession(t *testing.T, ctx context.Context, key string, inLine int) <-chan func() {
	t.Helper()
	got := make(chan func(), 1)
	go func() {
		release, err := AcquireSession(ctx, key)
		if err != nil {
			release = nil
		}
		got <- release
	}()
	for end := time.Now().Add(10 * time.Second); ; time.Sleep(time.Millisecond) {
		gates.Lock()
		g := gates.entries[key]
		ready := g != nil && g.users == inLine
		gates.Unlock()
		if ready {
			return got
		}
		if time.Now().After(end) {
			t.Fatalf("the request never got in line for %s", key)
		}
	}
}

func turnOf(t *testing.T, got <-chan func()) func() {
	t.Helper()
	select {
	case release := <-got:
		return release
	case <-time.After(10 * time.Second):
		t.Fatal("a queued request was left waiting")
		return nil
	}
}

func mustBeBusy(t *testing.T, key, when string) {
	t.Helper()
	if release, free := TryAcquireSession(key); free {
		release()
		t.Fatalf("the session was free %s", when)
	}
}

// Messages of one session queue up: ending one turn, or giving up a queued
// one, lets the next in and never a third beside it.
func TestSessionStaysTakenWhileRequestsQueue(t *testing.T) {
	first, err := AcquireSession(context.Background(), "queue")
	if err != nil {
		t.Fatal(err)
	}
	second := queueSession(t, context.Background(), "queue", 2)
	ctx, giveUp := context.WithCancel(context.Background())
	stopped := queueSession(t, ctx, "queue", 3)
	giveUp()
	if release := turnOf(t, stopped); release != nil {
		t.Fatal("a request given up while queued still got the session")
	}
	mustBeBusy(t, "queue", "after a queued request was given up, although a turn runs")

	first()
	releaseSecond := turnOf(t, second)
	mustBeBusy(t, "queue", "during the second turn")
	third := queueSession(t, context.Background(), "queue", 2)
	select {
	case <-third:
		t.Fatal("the third turn runs beside the second")
	default:
	}
	releaseSecond()
	turnOf(t, third)()

	release, free := TryAcquireSession("queue")
	if !free {
		t.Fatal("the session is still taken after its last turn")
	}
	// Taken by a try, the session holds a queued turn just the same.
	next := queueSession(t, context.Background(), "queue", 2)
	release()
	releaseNext := turnOf(t, next)
	mustBeBusy(t, "queue", "during the turn after a try")
	releaseNext()
}
