package main

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// lingeringClaude notes when each process of the session starts and is gone.
// Interrupted, it reports the turn's result at once but stays until
// $FAKE_DIR/hold is removed, like a claude that is still stopping its command.
// Other sessions leave at once.
const lingeringClaude = `#!/bin/sh
case "$*" in *sess-other*) exec "$CLI" "$@" ;; esac
trap 'touch "$FAKE_DIR/interrupted"' INT
echo start >> "$FAKE_DIR/runs"
"$CLI" "$@"
[ -e "$FAKE_DIR/interrupted" ] && echo '{"type":"result","subtype":"error_during_execution","is_error":true}'
while [ -e "$FAKE_DIR/hold" ]; do sleep 0.02; done
echo end >> "$FAKE_DIR/runs"
`

// Someone stops an answer and writes again at once: the stopped claude is
// still winding down, and a second one beside it would overwrite the session.
func TestMessageAfterAStopWaitsForTheStoppedProcess(t *testing.T) {
	e := newLiveEnv(t)
	bin := t.TempDir()
	t.Setenv("CLI", filepath.Join(bin, "cli.py"))
	for name, source := range map[string]string{"cli.py": fakeLiveClaude, "claude": lingeringClaude} {
		if err := os.WriteFile(filepath.Join(bin, name), []byte(source), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	// The process is never killed for staying, however slow the machine is.
	grace := abortExitGrace
	abortExitGrace = time.Minute
	t.Cleanup(func() { abortExitGrace = grace })
	var arrived atomic.Int32
	handler := e.srv.Config.Handler
	e.srv.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		arrived.Add(1)
		handler.ServeHTTP(w, r)
	})
	runs := func() string {
		data, _ := os.ReadFile(filepath.Join(e.dir, "runs"))
		return strings.Join(strings.Fields(string(data)), " ")
	}
	hold := filepath.Join(e.dir, "hold")
	t.Cleanup(func() { os.Remove(hold) })

	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	first := e.stream(ctx, "/v1/chat/completions", chatBody("sess-same", "u1", "busy", deadlineIn(time.Hour), nil))
	first.until("reply:Human: busy", 5*time.Second)
	e.touch("hold")
	stop()
	waitFor(t, "the stop to reach claude", func() bool {
		_, err := os.Stat(filepath.Join(e.dir, "interrupted"))
		return err == nil
	})

	secondCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	second := make(chan string, 1)
	url, body := e.srv.URL+"/v1/chat/completions", chatBody("sess-same", "u1", "second", deadlineIn(time.Hour), nil)
	go func() {
		req, _ := http.NewRequestWithContext(secondCtx, http.MethodPost, url, bytes.NewReader(body))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			second <- err.Error()
			return
		}
		defer resp.Body.Close()
		data, _ := io.ReadAll(resp.Body)
		second <- string(data)
	}()

	waitFor(t, "the message after the stop", func() bool { return arrived.Load() == 2 })

	// By the time another session is answered, the second would have started too.
	other := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-other", "u1", "hello", deadlineIn(time.Hour), nil))
	if got := other.rest(5 * time.Second); !strings.Contains(got, "reply:Human: hello") {
		t.Fatalf("another session:\n%s", got)
	}
	if got := runs(); got != "start" {
		t.Fatalf("processes of the session while the stopped one is still there: %s", got)
	}

	os.Remove(hold)
	if got := <-second; !strings.Contains(got, "reply:Human: second") {
		t.Fatalf("the message after the stop:\n%s", got)
	}
	waitFor(t, "the second process to leave", func() bool { return runs() == "start end start end" })
}
