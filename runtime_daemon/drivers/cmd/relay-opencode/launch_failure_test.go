package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/proc"
)

// scriptedOpencode is a 2.x CLI in shell: serve runs before the server starts,
// run is `opencode run`, other everything else. $here is its directory. calls
// lists how it was called. The node has no seat and no sessions of its own.
func scriptedOpencode(t *testing.T, serve, run, other string) (dir string, calls func() []string) {
	t.Helper()
	useGeneration(t, 2)
	withSessionState(t)
	t.Setenv(seatHomeEnv, t.TempDir())
	t.Setenv("XDG_DATA_HOME", t.TempDir())
	dir = fakeOpencode(t, fmt.Sprintf(`here=$(dirname "$0")
echo "$*" >> "$here/calls.txt"
case "$1" in
serve) %s
FAKE_OPENCODE_DIR="$here" exec %q "$@" ;;
run) %s ;;
*) %s ;;
esac
`, serve, os.Args[0], run, other))
	return dir, func() []string {
		data, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
		if len(data) == 0 {
			return nil
		}
		return strings.Split(strings.TrimSpace(string(data)), "\n")
	}
}

const (
	// answerRun answers in session ses_new and keeps the prompt.
	answerRun = `/bin/cat > "$here/stdin.txt"
echo '{"type":"step_start","sessionID":"ses_new","part":{"type":"step-start"}}'
echo '{"type":"text","sessionID":"ses_new","part":{"type":"text","text":"the answer"}}'
echo '{"type":"step_finish","sessionID":"ses_new","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`
	noServer = `echo 'Error: no space left' >&2; exit 1
`
	// oneServer lets only the first server start.
	oneServer = `if [ -e "$here/served" ]; then ` + noServer + `fi
: > "$here/served"
`
)

// askOpencode sends one message of session "client" through the HTTP handler.
func askOpencode(stream bool, extra map[string]any) *httptest.ResponseRecorder {
	body := map[string]any{"model": "opencode/opencode-go/m", "stream": stream, "session_id": "client",
		"messages": []map[string]string{{"role": "system", "content": "Rules."}, {"role": "user", "content": "hi"}}}
	for k, v := range extra {
		body[k] = v
	}
	data, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(data)))
	return rec
}

// The run that failed first is not the one that ends the turn: the second one
// cannot start, and only its reason tells the user what to do.
func TestSecondStartThatFailsIsExplained(t *testing.T) {
	for name, c := range map[string]struct {
		run, want string
		extra     map[string]any
	}{
		"other thinking level": {
			`/bin/cat > /dev/null
echo '{"type":"error","sessionID":"ses_a","error":{"type":"provider.no-route","message":"Variant unavailable for opencode-go/m: max"}}'
exit 1`,
			"opencode serve did not start: no space left", map[string]any{"effort": "max"},
		},
		"session gone": {
			`/bin/cat > /dev/null
echo 'Error: Session not found' >&2
exit 1`,
			"opencode could not start a new session: opencode serve did not start: no space left", nil,
		},
	} {
		for _, stream := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s stream=%v", name, stream), func(t *testing.T) {
				_, calls := scriptedOpencode(t, oneServer, c.run, "")
				if err := bindings.Set("client", "ses_old"); err != nil {
					t.Fatal(err)
				}
				rec := askOpencode(stream, c.extra)
				assertTurnFailed(t, rec, stream, c.want)
				if got := calls(); len(got) != 3 || !strings.HasPrefix(got[2], "serve ") {
					t.Fatalf("calls=%q", got)
				}
			})
		}
	}
}

// assertTurnFailed checks a turn that never got an answer: an error status, or
// in a stream a complete, flagged failure.
func assertTurnFailed(t *testing.T, rec *httptest.ResponseRecorder, stream bool, want string) {
	t.Helper()
	body := rec.Body.String()
	if !strings.Contains(body, want) {
		t.Fatalf("no %q in %s", want, body)
	}
	if !stream {
		if rec.Code != 500 {
			t.Errorf("code=%d", rec.Code)
		}
		return
	}
	for _, part := range []string{"[opencode error] ", `"x_relay_error":true`, `"finish_reason":"stop"`, "data: [DONE]"} {
		if !strings.Contains(body, part) {
			t.Errorf("no %s in %s", part, body)
		}
	}
}

func TestFirstStartThatFailsIsExplained(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			scriptedOpencode(t, noServer, answerRun, "")
			// Nothing was sent yet, so a stream can still answer with a status.
			rec := askOpencode(stream, nil)
			assertTurnFailed(t, rec, false, "opencode serve did not start: no space left")
		})
	}
	// A fork that had to wait has opened the stream already.
	t.Run("in an open stream", func(t *testing.T) {
		scriptedOpencode(t, noServer, answerRun, "")
		if err := bindings.Set("main", "ses_main"); err != nil {
			t.Fatal(err)
		}
		release, err := proc.AcquireSession(context.Background(), "main")
		if err != nil {
			t.Fatal(err)
		}
		input, _ := forkedInput(forkRequest(), "m", "", "")
		release()
		rec := httptest.NewRecorder()
		handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "m", false, "", nil, "topic", nil)
		assertTurnFailed(t, rec, true, "opencode serve did not start: no space left")
	})
}

// A runtime switch brings a session this node already has. Whatever goes wrong
// while the local copy is replaced, the conversation goes on.
func TestCarriedSessionThatCannotReplaceTheLocalCopy(t *testing.T) {
	carry := func(t *testing.T) (carried string) {
		t.Helper()
		if err := bindings.Set("client", "ses_old"); err != nil {
			t.Fatal(err)
		}
		carried = filepath.Join(sessionStore.AbsDir(), "client", carriedFile)
		if err := os.MkdirAll(filepath.Dir(carried), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(carried, []byte(`{"info":{"id":"ses_old"},"messages":[]}`), 0600); err != nil {
			t.Fatal(err)
		}
		needSQLite(t)
		if err := os.MkdirAll(filepath.Dir(sessionDB()), 0700); err != nil {
			t.Fatal(err)
		}
		seedDB(t, sessionDB(), `CREATE TABLE session_v2 (id TEXT PRIMARY KEY); INSERT INTO session_v2 VALUES ('ses_old');`)
		return carried
	}

	t.Run("the local copy cannot be deleted", func(t *testing.T) {
		_, calls := scriptedOpencode(t, "", answerRun, `[ "$2" = delete ] && exit 1; echo 'Session already exists'`)
		carried := carry(t)
		if body := askOpencode(true, nil).Body.String(); !strings.Contains(body, "the answer") || strings.Contains(body, "之前的会话记录已不存在") {
			t.Fatal(body)
		}
		got := calls()
		if len(got) != 4 || got[0] != "session import "+carried+" --standalone" || got[1] != "session delete ses_old --standalone" ||
			!strings.HasPrefix(got[2], "serve ") || !strings.Contains(got[3], "--session ses_old") {
			t.Fatalf("calls=%q", got)
		}
		if _, err := os.Stat(carried); !os.IsNotExist(err) {
			t.Error("the carried file must not be imported again at every message")
		}
	})

	t.Run("the carried copy cannot be imported", func(t *testing.T) {
		dir, calls := scriptedOpencode(t, "", answerRun, `if [ "$2" = delete ]; then mv "$here/without.db" "$XDG_DATA_HOME/opencode/opencode.db"; : > "$here/deleted"
elif [ -e "$here/deleted" ]; then echo 'Error: disk full' >&2; exit 1
else echo 'Session already exists'; fi`)
		carried := carry(t)
		seedDB(t, filepath.Join(dir, "without.db"), `CREATE TABLE session_v2 (id TEXT PRIMARY KEY);`)
		if body := askOpencode(true, map[string]any{"resume_fallback": "(earlier context)"}).Body.String(); !strings.Contains(body, "the answer") {
			t.Fatal(body)
		}
		got := calls()
		if len(got) != 5 || got[2] != "session import "+carried+" --standalone" || strings.Contains(got[4], "--session") {
			t.Fatalf("calls=%q", got)
		}
		if prompt, _ := os.ReadFile(filepath.Join(dir, "stdin.txt")); !strings.Contains(string(prompt), "(earlier context)") {
			t.Errorf("prompt=%q", prompt)
		}
		if bound := bindings.Get("client"); bound != "ses_new" {
			t.Errorf("binding=%q", bound)
		}
	})
}

// It runs before the turn has sent a byte: a command that hangs would hold the
// session until the platform gives up.
func TestMaintenanceCommandThatHangsIsKilled(t *testing.T) {
	dir := fakeOpencode(t, `echo $$ > "$(dirname "$0")/pid"
echo 'working on it'
exec /bin/sleep 30
`)
	type result struct {
		out string
		ok  bool
	}
	over := make(chan result, 1)
	go func() {
		out, ok := runCLI("", time.Second, "session", "import", "x")
		over <- result{out, ok}
	}()
	var got result
	select {
	case got = <-over:
	case <-time.After(10 * time.Second):
		t.Error("the command was not given up")
	}
	if got.ok || got.out != "" {
		t.Errorf("%+v", got)
	}
	data, _ := os.ReadFile(filepath.Join(dir, "pid"))
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		t.Fatalf("the command never ran: %v", err)
	}
	if err := syscall.Kill(pid, 0); err != syscall.ESRCH {
		_ = syscall.Kill(-pid, syscall.SIGKILL)
		t.Error("the command is still running")
	}
}

// Identity, permissions and "ask before writing" all live in the rules file: a
// turn must not run without it, or on an old one, with nobody noticing.
func TestTurnDoesNotRunWithoutItsRulesFile(t *testing.T) {
	for name, prepare := range map[string]func(t *testing.T, dir string){
		"no directory": func(t *testing.T, dir string) {
			if err := os.WriteFile(dir, nil, 0600); err != nil {
				t.Fatal(err)
			}
		},
		"no new file": func(t *testing.T, dir string) {
			if os.Geteuid() == 0 {
				t.Skip("root may write anywhere")
			}
			if err := os.Mkdir(dir, 0500); err != nil {
				t.Fatal(err)
			}
		},
		// Not even root can put a file in the place of a directory in use.
		"no replacing": func(t *testing.T, dir string) {
			if err := os.MkdirAll(filepath.Join(dir, "coreman_rules.md", "x"), 0700); err != nil {
				t.Fatal(err)
			}
		},
	} {
		t.Run(name, func(t *testing.T) {
			_, calls := scriptedOpencode(t, "", answerRun, "")
			dir := filepath.Join(sessionStore.AbsDir(), "client")
			if err := os.MkdirAll(sessionStore.AbsDir(), 0700); err != nil {
				t.Fatal(err)
			}
			prepare(t, dir)
			assertTurnFailed(t, askOpencode(true, nil), false, "could not stage the platform rules: ")
			if got := calls(); len(got) != 0 {
				t.Fatalf("opencode ran: %q", got)
			}
		})
	}
}

// The next message could not continue this session, so the turn must not look
// like an ordinary answer.
func TestSessionThatCannotBeBoundFailsTheTurn(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(fmt.Sprintf("stream=%v", stream), func(t *testing.T) {
			scriptedOpencode(t, "", answerRun, "")
			// A file where the directory belongs stops root as well.
			notADir := filepath.Join(t.TempDir(), "sessions")
			if err := os.WriteFile(notADir, nil, 0600); err != nil {
				t.Fatal(err)
			}
			bindings = newSessionMap(notADir) // withSessionState restores it
			rec := askOpencode(stream, nil)
			if !stream {
				assertTurnFailed(t, rec, false, "session persistence failed: ")
				return
			}
			var text, finish string
			for _, c := range chunks(t, rec.Body.String()) {
				for _, choice := range c.Choices {
					if choice.Delta != nil {
						text += choice.Delta.ContentString()
					}
					if choice.FinishReason != nil {
						finish = *choice.FinishReason
					}
				}
			}
			if !strings.Contains(text, "[opencode error] session persistence failed: ") || !strings.Contains(text, "the answer") || finish != "error" {
				t.Fatalf("finish=%q text=%q", finish, text)
			}
		})
	}
}
