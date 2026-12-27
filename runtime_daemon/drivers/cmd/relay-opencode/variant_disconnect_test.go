package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// The user can leave while the run without the refused variant is starting.
// Nobody would stop that one, and the session would stay busy until it ends.
func TestLeavingDuringTheVariantRetryStopsTheNewRun(t *testing.T) {
	useGeneration(t, 2)
	withSessionState(t)
	dir := fakeOpencode(t, fmt.Sprintf(`here=$(dirname "$0")
case "$1" in
serve)
  if [ -e "$here/refused" ]; then : > "$here/starting"; while [ ! -e "$here/go" ]; do sleep 0.01; done; fi
  FAKE_OPENCODE_DIR="$here" exec %q "$@" ;;
run)
  /bin/cat > /dev/null
  if [ ! -e "$here/refused" ]; then
    : > "$here/refused"
    echo '{"type":"error","sessionID":"ses_a","error":{"type":"provider.no-route","message":"Variant unavailable for opencode-go/m: max"}}'
    exit 1
  fi
  echo $$ > "$here/pid"
  exec sleep 300 ;;
esac
`, os.Args[0]))
	until := func(what string, cond func() bool) {
		t.Helper()
		for deadline := time.Now().Add(10 * time.Second); !cond(); time.Sleep(time.Millisecond) {
			if time.Now().After(deadline) {
				t.Errorf("timed out waiting for %s", what)
				return
			}
		}
	}
	req := &openai.ChatCompletionRequest{Effort: "max", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	in := buildInput(req, "opencode/opencode-go/m", "", "", "")
	in.SessionID = "s" // the turn runs on a server of its own
	ctx, leave := context.WithCancel(context.Background())
	defer leave()
	left := make(chan struct{})
	go func() {
		defer close(left)
		handleNonStreamResponse(httptest.NewRecorder(), httptest.NewRequest("POST", "/", nil).WithContext(ctx), in, "r", 1, "m", "", nil, "s", nil)
	}()
	until("the second server", func() bool {
		_, err := os.Stat(filepath.Join(dir, "starting"))
		return err == nil
	})
	leave()
	until("the first run to be stopped", func() bool {
		stacks := make([]byte, 1<<20)
		return !strings.Contains(string(stacks[:runtime.Stack(stacks, true)]), "proc.WatchDisconnect.func")
	})
	if err := os.WriteFile(filepath.Join(dir, "go"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	select {
	case <-left:
	case <-time.After(10 * time.Second):
		t.Error("the new run goes on after the user left")
		var pid int
		data, _ := os.ReadFile(filepath.Join(dir, "pid"))
		if _, _ = fmt.Sscan(string(data), &pid); pid > 0 {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			<-left
		}
	}
}
