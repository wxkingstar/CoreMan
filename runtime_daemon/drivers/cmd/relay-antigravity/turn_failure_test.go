package main

import (
	"bytes"
	"context"
	"encoding/json"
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

// hangLimit bounds everything that should happen at once; a turn that needs
// this long hangs.
const hangLimit = 10 * time.Second

// scriptedAnswers is how the CLI in shell answers each request.
var scriptedAnswers = []struct{ method, script string }{
	{"initialize", `answer '{"protocolVersion":1}'`},
	{"session/new", `answer '{"sessionId":"aaaaaaaa-0000-4000-8000-000000000001"}'`},
	{"session/resume", `answer '{}'`},
	{"session/set_config_option", `answer '{}'`},
	{"session/prompt", `say '{"method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"done"}}}}'
answer '{"stopReason":"end_turn"}'`},
	{"session/cancel", ``},
}

// scriptedAnswer is the ordinary answer to method.
func scriptedAnswer(method string) string {
	for _, step := range scriptedAnswers {
		if step.method == method {
			return step.script
		}
	}
	panic(method)
}

// scriptedAgy replaces the fake agy with one in shell that does what on says when a
// method arrives. In it $id is the request's id, `say` prints one line and
// `answer` a result. Requests go to the same log as those of the fake.
func scriptedAgy(t *testing.T, on map[string]string) (f *fake, pidFile string) {
	t.Helper()
	f = newFake(t, "ok")
	dir := t.TempDir()
	pidFile = filepath.Join(dir, "pid")
	script := `#!/bin/sh
echo $$ > '` + pidFile + `'
say() { printf '%s\n' "$1"; }
answer() { say "{\"id\":$id,\"result\":$1}"; }
note() { printf '{"msg":%s}\n' "$line" >> "$FAKE_LOG"; }
while IFS= read -r line; do
  note
  id=${line#*'"id":'}; id=${id%%,*}
  case "$line" in
`
	for _, step := range scriptedAnswers {
		if instead, ok := on[step.method]; ok {
			step.script = instead
		}
		script += `*'"method":"` + step.method + `"'*)` + "\n" + step.script + "\n;;\n"
	}
	agyBinary = filepath.Join(dir, "agy") // newFake restores it
	if err := os.WriteFile(agyBinary, []byte(script+"esac\ndone\n"), 0700); err != nil {
		t.Fatal(err)
	}
	return f, pidFile
}

// beginRequest sends a request and returns its response, how to leave, and its end.
func beginRequest(body map[string]any) (*httptest.ResponseRecorder, context.CancelFunc, <-chan struct{}) {
	data, _ := json.Marshal(body)
	ctx, leave := context.WithCancel(context.Background())
	rec, over := httptest.NewRecorder(), make(chan struct{})
	go func() {
		defer close(over)
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(data)).WithContext(ctx))
	}()
	return rec, leave, over
}

func endsSoon(over <-chan struct{}) bool {
	select {
	case <-over:
		return true
	case <-time.After(hangLimit):
		return false
	}
}

// postToEnd is post for a turn that must come to its end by itself.
func postToEnd(t *testing.T, body map[string]any) *httptest.ResponseRecorder {
	t.Helper()
	rec, leave, over := beginRequest(body)
	defer leave()
	if !endsSoon(over) {
		leave()
		endsSoon(over)
		t.Fatal("the turn did not end")
	}
	return rec
}

// leaveAtRequest sends a request and leaves as soon as the CLI has got method.
func leaveAtRequest(t *testing.T, f *fake, method string, body map[string]any) {
	t.Helper()
	_, leave, over := beginRequest(body)
	defer leave()
	for end := time.Now().Add(hangLimit); ; time.Sleep(5 * time.Millisecond) {
		if log, _ := os.ReadFile(f.log); bytes.Contains(log, []byte(`"method":"`+method+`"`)) {
			break
		}
		if time.Now().After(end) {
			t.Fatalf("the CLI never got %s", method)
		}
	}
	leave()
	if !endsSoon(over) {
		t.Fatal("the turn went on after the client left")
	}
}

func oneMessage(stream bool) map[string]any {
	return map[string]any{"stream": stream, "session_id": "s1", "messages": user("hi")}
}

// assertCLIExited waits until the process that wrote pidFile is gone.
func assertCLIExited(t *testing.T, pidFile string) {
	t.Helper()
	data, _ := os.ReadFile(pidFile)
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		t.Fatalf("no process was started: %v", err)
	}
	for end := time.Now().Add(hangLimit / 2); syscall.Kill(pid, 0) != syscall.ESRCH; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
			t.Fatal("the CLI is still running")
		}
	}
}

// Nobody can fill in what an MCP server asks for; without an answer its tool
// call, and the turn with it, would never end.
func TestOtherRequestsOfTheCLIAreDeclined(t *testing.T) {
	for i, method := range []string{"initialize", "session/new", "session/prompt"} {
		// Both sides count their own requests, so the CLI's may well have the
		// number of the one it is working on.
		for name, id := range map[string]string{"own id": `"q1"`, "same id": strconv.Itoa(i + 1)} {
			t.Run(method+" "+name, func(t *testing.T) {
				f, _ := scriptedAgy(t, map[string]string{method: `say '{"id":` + id + `,"method":"elicitation/create","params":{"message":"Which project?"}}'
IFS= read -r line
note
` + scriptedAnswer(method)})
				s := summarize(t, postToEnd(t, oneMessage(true)).Body.String())
				if s.text != "done" || s.finish != "stop" {
					t.Fatalf("%+v", s)
				}
				log, _ := os.ReadFile(f.log)
				if !bytes.Contains(log, []byte(`{"msg":{"error":{"code":-32601,"message":"not supported"},"id":`+id+`,`)) {
					t.Fatalf("requests=%s", log)
				}
			})
		}
	}
}

// session/new waits for the MCP servers, and one that never connects keeps agy
// from answering.
func TestRequestTheCLIDoesNotAnswerRunsIntoItsTimeLimit(t *testing.T) {
	_, pidFile := scriptedAgy(t, map[string]string{"session/new": ""})
	client, err := startACP(nil, "", nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), hangLimit)
	defer cancel()
	_, err = client.call(ctx, "session/new", map[string]any{}, 100*time.Millisecond, nil)
	client.close()
	if err == nil || !strings.Contains(err.Error(), "agy did not answer session/new within") {
		t.Fatal(err)
	}
	assertCLIExited(t, pidFile)
}

func TestLeavingDuringTheHandshakeEndsTheTurn(t *testing.T) {
	for _, c := range []struct {
		method string
		bound  bool
	}{{"initialize", false}, {"session/new", false}, {"session/resume", true}} {
		t.Run(c.method, func(t *testing.T) {
			f, pidFile := scriptedAgy(t, map[string]string{c.method: ""})
			if c.bound {
				if err := bindings.Set("s1", "aaaaaaaa-0000-4000-8000-000000000001"); err != nil {
					t.Fatal(err)
				}
			}
			leaveAtRequest(t, f, c.method, oneMessage(true))
			if len(f.params("session/prompt")) != 0 {
				t.Error("the message was sent although the user had stopped")
			}
			assertCLIExited(t, pidFile)
			release, free := proc.TryAcquireSession("s1")
			if !free {
				t.Fatal("the session's next message still has to wait")
			}
			release()
			if c.bound != (bindings.Get("s1") != "") {
				t.Errorf("binding=%q", bindings.Get("s1"))
			}
		})
	}
}

// Options are set with the conversation open; one that fails is passed over,
// so stopping there has to be noticed separately.
func TestLeavingWhileOptionsAreSetSendsNoPrompt(t *testing.T) {
	f, pidFile := scriptedAgy(t, map[string]string{"session/set_config_option": ""})
	body := oneMessage(true)
	body["effort"] = "high"
	leaveAtRequest(t, f, "session/set_config_option", body)
	assertCLIExited(t, pidFile)
	if len(f.params("session/prompt")) != 0 {
		t.Fatal("the message was sent although the user had stopped")
	}
}

func TestCLIThatExitsBeforeThePromptIsExplained(t *testing.T) {
	const reason = "echo 'starting' >&2\necho 'fatal: unknown option --x' >&2\n"
	for name, c := range map[string]struct {
		on    map[string]string
		want  string
		bound bool
	}{
		"at initialize":     {map[string]string{"initialize": reason + "exit 1"}, "agy exited before answering: fatal: unknown option --x", false},
		"at session/new":    {map[string]string{"session/new": reason + "exit 1"}, "agy exited before answering: fatal: unknown option --x", false},
		"without a word":    {map[string]string{"initialize": "exit 3"}, "agy exited before answering: exit status 3", false},
		"without a session": {map[string]string{"session/new": "answer '{}'"}, "agy did not return a session id", false},
		// The next request finds a closed pipe; the reason is still the CLI's.
		"after initialize":  {map[string]string{"initialize": reason + "exec 0<&-\n" + scriptedAnswer("initialize") + "\nexit 1"}, "agy exited before answering: fatal: unknown option --x", false},
		"after session/new": {map[string]string{"session/new": reason + "exec 0<&-\n" + scriptedAnswer("session/new") + "\nexit 1"}, "agy exited before answering: fatal: unknown option --x", true},
	} {
		t.Run(name, func(t *testing.T) {
			f, pidFile := scriptedAgy(t, c.on)
			s := summarize(t, postToEnd(t, oneMessage(true)).Body.String())
			if s.text != "\n\n"+errorMarker+c.want || !s.relayError || s.finish != "error" {
				t.Fatalf("%+v", s)
			}
			if len(f.params("session/prompt")) != 0 {
				t.Error("a prompt was sent without a conversation")
			}
			if c.bound != (bindings.Get("s1") != "") {
				t.Errorf("binding=%q", bindings.Get("s1"))
			}
			assertCLIExited(t, pidFile)
		})
	}
}

// Every message starts a process: one left behind each time fills the node.
func TestCLIEndsWithTheTurn(t *testing.T) {
	t.Run("answered", func(t *testing.T) {
		_, pidFile := scriptedAgy(t, nil)
		if s := summarize(t, postToEnd(t, oneMessage(true)).Body.String()); s.text != "done" {
			t.Fatalf("%+v", s)
		}
		assertCLIExited(t, pidFile)
	})
	t.Run("failed", func(t *testing.T) {
		_, pidFile := scriptedAgy(t, map[string]string{"session/prompt": `say "{\"id\":$id,\"error\":{\"code\":-32603,\"message\":\"quota exceeded\"}}"`})
		if s := summarize(t, postToEnd(t, oneMessage(true)).Body.String()); !strings.Contains(s.text, "quota exceeded") {
			t.Fatalf("%+v", s)
		}
		assertCLIExited(t, pidFile)
	})
	// The driver gives it three seconds before it kills it.
	t.Run("answered, but ignores its stdin", func(t *testing.T) {
		_, pidFile := scriptedAgy(t, map[string]string{"session/prompt": scriptedAnswer("session/prompt") + "\nexec /bin/sleep 30"})
		if s := summarize(t, postToEnd(t, oneMessage(true)).Body.String()); s.text != "done" {
			t.Fatalf("%+v", s)
		}
		assertCLIExited(t, pidFile)
	})
	t.Run("stopped", func(t *testing.T) {
		f, pidFile := scriptedAgy(t, map[string]string{
			"session/prompt": "prompt=$id",
			"session/cancel": `id=$prompt; answer '{"stopReason":"cancelled"}'`,
		})
		leaveAtRequest(t, f, "session/prompt", oneMessage(true))
		if len(f.params("session/cancel")) != 1 {
			t.Error("the turn was not cancelled")
		}
		assertCLIExited(t, pidFile)
	})
}

// The next message could not continue this conversation, so the turn must not
// look like an ordinary answer.
func TestConversationThatCannotBeBoundFailsTheTurn(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(strconv.FormatBool(stream), func(t *testing.T) {
			f, _ := scriptedAgy(t, nil)
			// A file where the directory belongs stops root as well.
			notADir := filepath.Join(t.TempDir(), "sessions")
			if err := os.WriteFile(notADir, nil, 0600); err != nil {
				t.Fatal(err)
			}
			bindings = newSessionMap(notADir) // newFake restores it
			rec := postToEnd(t, oneMessage(stream))
			if !strings.Contains(rec.Body.String(), "session persistence failed: ") {
				t.Fatal(rec.Body.String())
			}
			if stream {
				if s := summarize(t, rec.Body.String()); s.finish != "error" || !s.relayError {
					t.Fatalf("%+v", s)
				}
			} else if rec.Code != 500 {
				t.Fatalf("code=%d", rec.Code)
			}
			if len(f.params("session/prompt")) != 0 {
				t.Error("the message was sent although its conversation is lost")
			}
		})
	}
}

// blockPath puts a directory that is not empty at path: no file can be written
// there and it cannot be removed, not even by root.
func blockPath(t *testing.T, path string) {
	t.Helper()
	if err := os.RemoveAll(path); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(path, "x"), 0700); err != nil {
		t.Fatal(err)
	}
}

func messageWithRules(stream bool, rules string) map[string]any {
	body := oneMessage(stream)
	body["messages"] = []map[string]any{{"role": "system", "content": rules}, {"role": "user", "content": "hi"}}
	return body
}

// Identity, permissions and "ask before writing" all live in the rules: a turn
// must not run without them, or on old ones, with nobody noticing.
func TestTurnDoesNotRunWithoutItsRules(t *testing.T) {
	const failure = "could not stage the platform rules: "
	for _, stream := range []bool{true, false} {
		t.Run("new conversation, stream="+strconv.FormatBool(stream), func(t *testing.T) {
			f, _ := scriptedAgy(t, nil)
			dir := sessionRulesDir("s1")
			if err := os.MkdirAll(filepath.Dir(dir), 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(dir, nil, 0600); err != nil {
				t.Fatal(err)
			}
			rec := postToEnd(t, messageWithRules(stream, "Rules."))
			if !strings.Contains(rec.Body.String(), failure) {
				t.Fatal(rec.Body.String())
			}
			if stream {
				if s := summarize(t, rec.Body.String()); s.finish != "error" || !s.relayError {
					t.Fatalf("%+v", s)
				}
			} else if rec.Code != 500 {
				t.Fatalf("code=%d", rec.Code)
			}
			if got := f.requests(); len(got) != 0 {
				t.Fatalf("the CLI ran: %v", got)
			}
		})
	}
	large := strings.Repeat("policy line\n", 4000)
	for name, c := range map[string]struct{ blocked, rules string }{
		"changed":               {rulesFile, "Rules v2."},
		"changed to large ones": {fullRulesFile, large},
		"changed back":          {rulesFile, "Rules."},
		"dropped":               {rulesFile, ""},
		// Older rules that cannot be taken away would stay in force.
		"changed, large ones stay":            {fullRulesFile, "Rules v2."},
		"changed to large ones, others stay":  {rulesFile, large},
		"changed to large ones, not recorded": {noticedFile, large},
		"dropped, large ones stay":            {fullRulesFile, ""},
	} {
		t.Run("continued conversation, rules "+name, func(t *testing.T) {
			f, _ := scriptedAgy(t, nil)
			postToEnd(t, messageWithRules(true, "Rules."))
			blockPath(t, filepath.Join(sessionRulesDir("s1"), c.blocked))
			s := summarize(t, postToEnd(t, messageWithRules(true, c.rules)).Body.String())
			if !strings.Contains(s.text, failure) || s.finish != "error" {
				t.Fatalf("%+v", s)
			}
			if n := len(f.params("session/prompt")); n != 1 {
				t.Fatalf("%d prompts, want only the first turn's", n)
			}
		})
	}
	t.Run("conversation that has to start over", func(t *testing.T) {
		f, _ := scriptedAgy(t, map[string]string{"session/resume": `say "{\"id\":$id,\"error\":{\"code\":-32603,\"message\":\"Session not found: x\"}}"`})
		if err := bindings.Set("s1", "aaaaaaaa-0000-4000-8000-000000000001"); err != nil {
			t.Fatal(err)
		}
		blockPath(t, filepath.Join(sessionRulesDir("s1"), startedFile))
		s := summarize(t, postToEnd(t, messageWithRules(true, "Rules.")).Body.String())
		if !strings.Contains(s.text, failure) || s.finish != "error" {
			t.Fatalf("%+v", s)
		}
		if len(f.params("session/resume")) != 1 || len(f.params("session/new")) != 0 {
			t.Fatalf("requests=%v", f.requests())
		}
	})
	// The rule file of the conversation before it would override the new rules.
	t.Run("new conversation, rules of the last one stay", func(t *testing.T) {
		f, _ := scriptedAgy(t, nil)
		blockPath(t, filepath.Join(sessionRulesDir("s1"), rulesFile))
		s := summarize(t, postToEnd(t, messageWithRules(true, "Rules.")).Body.String())
		if !strings.Contains(s.text, failure) || s.finish != "error" {
			t.Fatalf("%+v", s)
		}
		if got := f.requests(); len(got) != 0 {
			t.Fatalf("the CLI ran: %v", got)
		}
	})
}
