package main

import (
	"context"
	"errors"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const (
	acceptCall = `say "{\"id\":$id,\"result\":{}}"
`
	refuseCall = `say "{\"id\":$id,\"error\":{\"code\":-32601,\"message\":\"not on this version\"}}"
`
	// deafAfterwards goes on without reading, so a closed stdin does not end it.
	deafAfterwards = `exec /bin/sleep 30
`
)

// scriptedAppServer is a `codex app-server` that does what on says when a
// method arrives; it says nothing to any other.
func scriptedAppServer(on map[string]string) string {
	script := logPID + `echo 'warming up' >&2
echo 'out of memory' >&2
say() { printf '%s\n' "$1"; }
while IFS= read -r line; do
  id=${line#*'"id":'}; id=${id%%,*}
  case "$line" in
`
	if _, ok := on["initialize"]; !ok {
		script += `*'"method":"initialize"'*)` + "\n" + acceptCall + ";;\n"
	}
	for method, answer := range on {
		script += `*'"method":"` + method + `"'*)` + "\n" + answer + "\n;;\n"
	}
	return script + "esac\ndone\n"
}

// silentFor is how long the tests let codex keep silent: the real limits are
// minutes.
const silentFor = 500 * time.Millisecond

// A compaction holds back every message of its conversation, so whatever codex
// does, it has to end.
func TestCompactionEndsWithCodexOrItsTimeLimit(t *testing.T) {
	const begun = acceptCall + `say '{"method":"item/started","params":{"item":{"type":"contextCompaction","id":"c"}}}'
`
	for name, c := range map[string]struct {
		compact string
		want    string // "" for the time limit
	}{
		"exits instead of starting": {"exit 1", "codex app-server exited: "},
		"exits halfway":             {begun + "exit 1", "codex app-server exited: "},
		"refuses":                   {refuseCall, "not on this version"},
		"never answers":             {"", ""},
		"never finishes":            {begun, ""},
	} {
		t.Run(name, func(t *testing.T) {
			pids := pidLog(t)
			dir := fakeCodex(t, scriptedAppServer(map[string]string{"thread/resume": acceptCall, "thread/compact/start": c.compact}))
			limit := hangLimit * 3 // a codex that is gone must not take that long
			if c.want == "" {
				limit = silentFor
			}
			ctx, cancel := context.WithTimeout(context.Background(), limit)
			defer cancel()
			var err error
			finishesInTime(t, func() { err = compactViaAppServer(ctx, "t", "", dir, "", "") })
			if c.want == "" {
				if !errors.Is(err, context.DeadlineExceeded) {
					t.Fatal(err)
				}
			} else if err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatal(err)
			}
			assertProcessesExited(t, pids())
		})
	}
}

// What codex printed last is all the log has to explain the exit.
func TestExitOfTheAppServerCarriesItsLastWords(t *testing.T) {
	pidLog(t)
	dir := fakeCodex(t, scriptedAppServer(map[string]string{"thread/resume": "exit 1"}))
	ctx, cancel := context.WithTimeout(context.Background(), hangLimit)
	defer cancel()
	srv, err := startAppServer(ctx, dir)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.close()
	// stderr is read on the side, so let it arrive before the exit.
	waitUntilTrue(t, "codex prints its last words", func() bool { return strings.Contains(srv.stderr.String(), "out of memory") })
	if _, err := srv.call("thread/resume", map[string]string{}); err == nil || err.Error() != "codex app-server exited: out of memory" {
		t.Fatal(err)
	}
}

// The same failures as the user meets them: the message that waited is
// answered, and the next one does not wait again.
func TestConversationGoesOnAfterAFailedCompaction(t *testing.T) {
	for name, compact := range map[string]string{"codex exits": "exit 1", "codex keeps silent": ":"} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			pids := pidLog(t)
			thread := "t-" + strings.ReplaceAll(name, " ", "-")
			dir := fakeCodex(t, logPID+appServerStub(resumeAs(thread)+` ;;
    *'"method":"thread/compact/start"'*) `+compact, answerOn(thread, "the answer")))
			writeContextRollout(t, thread, 400000, 475000)
			old := runCompaction
			runCompaction = func(ctx context.Context, threadID, path, workingDir, model, systemPrompt string) error {
				if _, limited := ctx.Deadline(); !limited {
					t.Error("the compaction has no time limit of its own")
				}
				ctx, cancel := context.WithTimeout(ctx, silentFor)
				defer cancel()
				return compactViaAppServer(ctx, threadID, path, workingDir, model, systemPrompt)
			}
			t.Cleanup(func() {
				runCompaction = old
				compactMu.Lock()
				delete(compactFails, thread)
				compactMu.Unlock()
			})
			for i, waits := range []bool{true, false} {
				rec := httptest.NewRecorder()
				finishesInTime(t, func() {
					handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), buildCodexInput(appRequest("s"), "m", thread, ""), "r", 1, "m", false, dir, nil, "s", nil)
				})
				body := rec.Body.String()
				if !strings.Contains(body, "the answer") || !strings.Contains(body, `"finish_reason":"stop"`) {
					t.Fatalf("message %d: %s", i+1, body)
				}
				if strings.Contains(body, "正在压缩上下文") != waits {
					t.Fatalf("message %d waits for a compaction: %v, want %v", i+1, !waits, waits)
				}
			}
			if n := len(pids()); n != 3 {
				t.Errorf("%d processes, want one compaction and two turns", n)
			}
			assertProcessesExited(t, pids())
		})
	}
}

func TestForkEndsWithCodexOrItsTimeLimit(t *testing.T) {
	for _, method := range []string{"thread/turns/list", "thread/fork"} {
		busy := method == "thread/turns/list" // only a busy source is asked for its turns
		t.Run(method+" exits", func(t *testing.T) {
			pids := pidLog(t)
			dir := fakeCodex(t, scriptedAppServer(map[string]string{method: "exit 1"}))
			var err error
			finishesInTime(t, func() { _, err = forkViaAppServer(context.Background(), "main-thread", dir, busy) })
			if err == nil || !strings.Contains(err.Error(), "codex app-server exited: ") {
				t.Fatal(err)
			}
			assertProcessesExited(t, pids())
		})
		t.Run(method+" silent", func(t *testing.T) {
			pids := pidLog(t)
			dir := fakeCodex(t, scriptedAppServer(nil))
			ctx, cancel := context.WithTimeout(context.Background(), silentFor)
			defer cancel()
			var err error
			finishesInTime(t, func() { _, err = forkViaAppServer(ctx, "main-thread", dir, busy) })
			if !errors.Is(err, context.DeadlineExceeded) {
				t.Fatal(err)
			}
			assertProcessesExited(t, pids())
		})
	}
	t.Run("the topic still continues the group", func(t *testing.T) {
		withSessionState(t)
		pidLog(t)
		fakeCodex(t, scriptedAppServer(map[string]string{"thread/fork": "exit 1"}))
		if err := threads.Set("main", "main-thread"); err != nil {
			t.Fatal(err)
		}
		old := forkThreadVia
		t.Cleanup(func() { forkThreadVia = old })
		forkThreadVia = func(ctx context.Context, threadID, workingDir string, busy bool) (string, error) {
			if _, limited := ctx.Deadline(); !limited {
				t.Error("the fork has no time limit")
			}
			return old(ctx, threadID, workingDir, busy)
		}
		var input codexInput
		finishesInTime(t, func() { input, _ = forkedInput(forkRequest(), "m", "") })
		if len(input.Args) < 3 || strings.Join(input.Args[:3], " ") != "exec fork main-thread" {
			t.Fatalf("args=%v", input.Args)
		}
		if input.App != nil {
			t.Fatal("the turn would resume the group's own thread")
		}
	})
}

func TestAppServerThatDoesNotStartIsReportedAndClosed(t *testing.T) {
	compact := func(dir string) (err error) {
		finishesInTime(t, func() { err = compactViaAppServer(context.Background(), "t", "", dir, "", "") })
		return err
	}
	t.Run("no codex", func(t *testing.T) {
		t.Setenv("PATH", t.TempDir())
		if err := compact(""); err == nil || !strings.Contains(err.Error(), "failed to start codex app-server") {
			t.Fatal(err)
		}
	})
	t.Run("initialize refused", func(t *testing.T) {
		pids := pidLog(t)
		dir := fakeCodex(t, scriptedAppServer(map[string]string{"initialize": refuseCall}))
		if err := compact(dir); err == nil || !strings.Contains(err.Error(), "initialize: ") || !strings.Contains(err.Error(), "not on this version") {
			t.Fatal(err)
		}
		assertProcessesExited(t, pids())
	})
	t.Run("stdin closed after initialize", func(t *testing.T) {
		pids := pidLog(t)
		dir := fakeCodex(t, scriptedAppServer(map[string]string{"initialize": "exec 0<&-\n" + acceptCall + deafAfterwards}))
		if err := compact(dir); err == nil {
			t.Fatal("no error")
		}
		assertProcessesExited(t, pids())
	})
}

// A process that stays holds the thread's writer lock. codex normally ends
// with its stdin; one that does not is killed.
func TestAppServerIsClosedAfterItsWork(t *testing.T) {
	for name, afterwards := range map[string]string{"ends with its stdin": "", "ignores its stdin": deafAfterwards} {
		t.Run("compaction, codex "+name, func(t *testing.T) {
			pids := pidLog(t)
			dir := fakeCodex(t, scriptedAppServer(map[string]string{"thread/resume": acceptCall,
				"thread/compact/start": acceptCall + `say '{"method":"item/completed","params":{"item":{"type":"contextCompaction","id":"c"}}}'
` + afterwards}))
			var err error
			finishesInTime(t, func() { err = compactViaAppServer(context.Background(), "t", "", dir, "", "") })
			if err != nil {
				t.Fatal(err)
			}
			assertProcessesExited(t, pids())
		})
		t.Run("fork, codex "+name, func(t *testing.T) {
			pids := pidLog(t)
			dir := fakeCodex(t, scriptedAppServer(map[string]string{"thread/fork": resumeAs("forked-thread") + "\n" + afterwards}))
			var forked string
			var err error
			finishesInTime(t, func() { forked, err = forkViaAppServer(context.Background(), "main-thread", dir, false) })
			if err != nil || forked != "forked-thread" {
				t.Fatal(forked, err)
			}
			assertProcessesExited(t, pids())
		})
	}
}
