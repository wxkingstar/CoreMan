package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// codexCLI is a fake codex and the log of what it was sent. Each process logs
// "OPEN <pid>" when it starts and "CLOSED <pid>" when its stdin ended.
type codexCLI struct {
	t        *testing.T
	log, dir string
}

func newCodexCLI(t *testing.T, stub string) *codexCLI {
	t.Helper()
	c := &codexCLI{t: t, log: filepath.Join(t.TempDir(), "app.log")}
	t.Setenv("APPLOG", c.log)
	withSessionState(t)
	c.dir = fakeCodex(t, logLifetime(stub))
	return c
}

func logLifetime(stub string) string {
	return `echo "OPEN $$" >> "$APPLOG"
` + stub + `echo "CLOSED $$" >> "$APPLOG"
`
}

// swapStub changes one part of a stub that the shared helpers do not vary.
func swapStub(t *testing.T, stub, old, replacement string) string {
	t.Helper()
	if strings.Count(stub, old) != 1 {
		t.Fatalf("the stub does not have exactly one %q", old)
	}
	return strings.Replace(stub, old, replacement, 1)
}

func (c *codexCLI) entries() []string {
	data, _ := os.ReadFile(c.log)
	return strings.Split(strings.TrimSpace(string(data)), "\n")
}

// find returns the positions of the log entries containing text.
func (c *codexCLI) find(text string) []int {
	var at []int
	for i, entry := range c.entries() {
		if strings.Contains(entry, text) {
			at = append(at, i)
		}
	}
	return at
}

// params returns the params of every request of a method, in order.
func (c *codexCLI) params(method string) []map[string]any {
	c.t.Helper()
	var all []map[string]any
	for _, entry := range c.entries() {
		var request struct {
			Method string
			Params map[string]any
		}
		if json.Unmarshal([]byte(entry), &request) == nil && request.Method == method {
			all = append(all, request.Params)
		}
	}
	return all
}

func waitUntil(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
	}
}

// platformTurn is one request the platform streams.
type platformTurn struct {
	t      *testing.T
	stop   context.CancelFunc // the platform hangs up
	result chan string
}

func beginTurn(t *testing.T, body map[string]any) *platformTurn {
	t.Helper()
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	return postTurn(t, strings.NewReader(string(raw)))
}

func postTurn(t *testing.T, body io.Reader) *platformTurn {
	ctx, stop := context.WithCancel(context.Background())
	turn := &platformTurn{t: t, stop: stop, result: make(chan string, 1)}
	over := make(chan struct{})
	go func() {
		defer close(over)
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", body).WithContext(ctx))
		turn.result <- rec.Body.String()
	}()
	t.Cleanup(func() { stop(); <-over })
	return turn
}

// wait returns the stream once it ended. A turn nobody interrupted would only
// be killed after 8 seconds, so 6 tell the two apart.
func (turn *platformTurn) wait() string {
	turn.t.Helper()
	select {
	case body := <-turn.result:
		return body
	case <-time.After(6 * time.Second):
		turn.t.Fatal("the turn did not end")
		return ""
	}
}

func message(session string, content any) map[string]any {
	return map[string]any{
		"model": "codex/m", "stream": true, "stream_options": map[string]bool{"include_usage": true},
		"session_id": session, "messages": []map[string]any{{"role": "user", "content": content}},
	}
}

// runningApp waits until a session's turn runs and its stream follows it, which
// the binding shows: leaving before the first output kills codex outright.
func runningApp(t *testing.T, session string) *appRun {
	t.Helper()
	waitTurn(t, session)
	waitUntil(t, "the binding", func() bool { return threads.Get(session) != "" })
	appRunsMu.Lock()
	defer appRunsMu.Unlock()
	return appTurns[session]
}

// The platform sends a message again under the same id when it did not hear
// back; the model must not see it twice.
func TestRepeatedSteerReachesTheModelOnce(t *testing.T) {
	stub := swapStub(t, appServerStub("", turnBegun), steerStub, `say "{\"id\":$id,\"result\":{\"turnId\":\"u1\"}}"
      case "$line" in *'"clientUserMessageId":"78"'*)
      say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"userMessage","id":"m1","clientId":"77"}}}'
      say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"userMessage","id":"m2","clientId":"78"}}}'
      say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}' ;;
      esac`)
	cli := newCodexCLI(t, stub)
	turn := beginTurn(t, message("s-repeat", "hi"))
	waitTurn(t, "s-repeat")
	for range 2 {
		if rec := postSteer("s-repeat", "77", "add one more"); rec.Code != http.StatusOK {
			t.Fatalf("steer: %d %s", rec.Code, rec.Body)
		}
	}
	if rec := postSteer("s-repeat", "78", "that is all"); rec.Code != http.StatusOK {
		t.Fatalf("another message: %d %s", rec.Code, rec.Body)
	}
	body := turn.wait()
	var sent []any
	for _, p := range cli.params("turn/steer") {
		sent = append(sent, p["clientUserMessageId"])
	}
	if len(sent) != 2 || sent[0] != "77" || sent[1] != "78" {
		t.Fatalf("codex was sent %v", sent)
	}
	for _, id := range []string{"77", "78"} {
		if strings.Count(body, `"x_runtime":{"steered":"`+id+`"}`) != 1 {
			t.Fatalf("message %s must be reported as read once:\n%s", id, body)
		}
	}
}

// A refusal is told apart from "no turn", and leaves the id free for the
// platform's next attempt.
func TestRefusedSteerCanBeSentAgain(t *testing.T) {
	stub := swapStub(t, appServerStub("", turnBegun), steerStub, `if [ -z "$refused" ]; then
        refused=1; say "{\"id\":$id,\"error\":{\"code\":-32600,\"message\":\"turn is not steerable yet\"}}"
      else
        `+steerStub+`
      fi`)
	cli := newCodexCLI(t, stub)
	turn := beginTurn(t, message("s-refused", "hi"))
	waitTurn(t, "s-refused")
	rec := postSteer("s-refused", "77", "make it red")
	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "steer_refused") || !strings.Contains(rec.Body.String(), "turn is not steerable yet") {
		t.Fatalf("refused: %d %s", rec.Code, rec.Body)
	}
	if rec := postSteer("s-refused", "77", "make it red"); rec.Code != http.StatusOK {
		t.Fatalf("again: %d %s", rec.Code, rec.Body)
	}
	body := turn.wait()
	if n := len(cli.params("turn/steer")); n != 2 {
		t.Fatalf("codex was asked %d times", n)
	}
	if strings.Count(body, `"x_runtime":{"steered":"77"}`) != 1 || !strings.Contains(body, "steered answer") {
		t.Fatal(body)
	}
}

// Codex refuses to start a turn when the quota is used up, for one: the user
// reads why, once, and the conversation goes on in the same thread afterwards.
func TestRefusedTurnStartTellsTheReason(t *testing.T) {
	newCodexCLI(t, appServerStub("", `say "{\"id\":$id,\"error\":{\"code\":-32000,\"message\":\"You hit your usage limit.\"}}"`))
	body := beginTurn(t, message("s-limit", "hi")).wait()
	if strings.Count(body, "You hit your usage limit.") != 1 || !strings.Contains(body, "[codex error] ") || strings.Contains(body, "incomplete_result") {
		t.Fatalf("the reason must be shown once:\n%s", body)
	}
	if !strings.Contains(body, `"finish_reason":"error"`) {
		t.Fatal(body)
	}
	if got := threads.Get("s-limit"); got != "fresh-thread" {
		t.Fatalf("binding = %q", got)
	}
}

// The process kept from the last turn took the message and answered it, so a
// new process must not ask once more.
func TestRefusedTurnStartIsNotRetriedOnANewProcess(t *testing.T) {
	b := newWarmBench(t, reloaded, `case "$line" in
*GO-ON*) say "{\"id\":$id,\"error\":{\"code\":-32000,\"message\":\"You hit your usage limit.\"}}" ;;
*) `+answerOn("fresh-thread", "ok")+` ;;
esac`)
	b.turn(personRequest("s", "ann", "FIRST"), "m")
	next := personRequest("s", "ann", "SECOND")
	next.Messages = append(next.Messages, openai.ChatMessage{Role: "user", Content: json.RawMessage(`"GO-ON"`)})
	if body := b.turn(next, "m"); strings.Count(body, "You hit your usage limit.") != 1 || !strings.Contains(body, `"finish_reason":"error"`) {
		t.Fatal(body)
	}
	if processes := b.processes(); len(processes) != 1 || strings.Count(processes[0], `"method":"turn/start"`) != 2 {
		t.Fatalf("the refused turn was started again:\n%s", strings.Join(processes, "\n---\n"))
	}
}

func TestCodexGoneAtTurnStartIsIncomplete(t *testing.T) {
	newCodexCLI(t, appServerStub("", "exit 3"))
	body := beginTurn(t, message("s-gone", "hi")).wait()
	if !strings.Contains(body, "incomplete_result") || !strings.Contains(body, "exit status 3") || strings.Contains(body, errAppClosed.Error()) {
		t.Fatal(body)
	}
}

// Stopped before codex has named the turn, there is nothing to interrupt yet;
// the interrupt follows as soon as there is.
func TestStopWhileTheTurnIsStartingInterruptsIt(t *testing.T) {
	begin := filepath.Join(t.TempDir(), "begin")
	t.Setenv("BEGIN", begin)
	cli := newCodexCLI(t, appServerStub("", `while [ ! -e "$BEGIN" ]; do /bin/sleep 0.01; done
`+turnBegun))
	turn := beginTurn(t, message("s-early", "hi"))
	// As in runningApp, except that this turn is never open to steering.
	waitUntil(t, "turn/start", func() bool {
		return threads.Get("s-early") != "" && len(cli.params("turn/start")) == 1
	})
	turn.stop()
	waitUntil(t, "the stop to be noted", func() bool {
		appRunsMu.Lock()
		defer appRunsMu.Unlock()
		for _, run := range appRuns {
			run.mu.Lock()
			noted := run.aborting
			run.mu.Unlock()
			if noted {
				return true
			}
		}
		return false
	})
	if len(cli.params("turn/interrupt")) != 0 {
		t.Fatal("there was no turn to interrupt yet")
	}
	if err := os.WriteFile(begin, nil, 0600); err != nil {
		t.Fatal(err)
	}
	turn.wait()
	if p := cli.params("turn/interrupt"); len(p) != 1 || p[0]["turnId"] != "u1" || p[0]["threadId"] != "fresh-thread" {
		t.Fatalf("turn/interrupt = %v", p)
	}
}

// Closing codex without the interrupt would end the turn without its usage.
func TestDriverShutdownInterruptsTheRunningTurnFirst(t *testing.T) {
	cli := newCodexCLI(t, appServerStub("", turnBegun))
	turn := beginTurn(t, message("s-shutdown", "hi"))
	run := runningApp(t, "s-shutdown")
	run.mu.Lock()
	p := run.proc
	run.mu.Unlock()
	p.interrupt() // what proc.Shutdown calls
	turn.wait()
	interrupted, closed := cli.find(`"method":"turn/interrupt"`), cli.find("CLOSED")
	if len(interrupted) != 1 || len(closed) != 1 || interrupted[0] > closed[0] {
		t.Fatalf("interrupted at %v, closed at %v:\n%s", interrupted, closed, strings.Join(cli.entries(), "\n"))
	}
}

// Codex counts a thread's usage in total. What a stopped turn spent is counted
// for that turn, and not once more for the next one.
func TestStoppedTurnIsMeteredOnce(t *testing.T) {
	used := func(input, cached, output string) string {
		return `say '{"method":"thread/tokenUsage/updated","params":{"threadId":"fresh-thread","tokenUsage":{"total":{"inputTokens":` + input + `,"cachedInputTokens":` + cached + `,"outputTokens":` + output + `}}}}'
`
	}
	stub := appServerStub(resumeAs("fresh-thread"), `case "$line" in
*WAIT*) `+turnBegun+` ;;
*) `+used("400", "150", "40")+answerOn("fresh-thread", "ok")+` ;;
esac`)
	stub = swapStub(t, stub, `*'"method":"turn/interrupt"'*) `, `*'"method":"turn/interrupt"'*) `+used("300", "100", "30"))
	newCodexCLI(t, stub)
	oldMeter, oldStats := meter, stats
	meter, stats = newUsageMeter(sessionStore.AbsDir()), openai.NewStats()
	t.Cleanup(func() { meter, stats = oldMeter, oldStats })

	stopped := beginTurn(t, message("s-meter", "WAIT"))
	runningApp(t, "s-meter")
	stopped.stop()
	stopped.wait()
	if got := stats.Snapshot(); got.InputTokens != 200 || got.CacheRead != 100 || got.OutputTokens != 30 {
		t.Fatalf("the stopped turn was counted as %+v", got)
	}

	body := beginTurn(t, message("s-meter", "go on")).wait()
	if !strings.Contains(body, `"prompt_tokens":100,"completion_tokens":10`) {
		t.Fatalf("the next turn spent 50 new, 50 cached and 10 output tokens:\n%s", body)
	}
	if got := stats.Snapshot(); got.InputTokens != 250 || got.CacheRead != 150 || got.OutputTokens != 40 {
		t.Fatalf("both turns were counted as %+v", got)
	}
}
