package main

import (
	"bytes"
	"context"
	"encoding/json"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// appServerStub is a `codex app-server` that answers the handshake, runs resume
// on thread/resume and turn on turn/start (both shell). In them $id is the
// request's id, $line the request, and `say` prints one JSON line. With $APPLOG
// set, every request is recorded there.
func appServerStub(resume, turn string) string {
	return `say() { printf '%s\n' "$1"; }
[ -n "$APPLOG" ] && say "ARGS $* ENV $BOT_TOKEN_DEMO" >> "$APPLOG"
while IFS= read -r line; do
  [ -n "$APPLOG" ] && say "$line" >> "$APPLOG"
  id=${line#*'"id":'}; id=${id%%,*}
  case "$line" in
    *'"method":"initialize"'*) say "{\"id\":$id,\"result\":{}}" ;;
    *'"method":"thread/start"'*) say "{\"id\":$id,\"result\":{\"thread\":{\"id\":\"fresh-thread\"}}}" ;;
    *'"method":"thread/resume"'*) ` + resume + ` ;;
    *'"method":"turn/start"'*) ` + turn + ` ;;
    *'"method":"thread/backgroundTerminals/list"'*) say "{\"id\":$id,\"result\":{\"data\":[$TERMINALS],\"nextCursor\":null}}" ;;
    *'"method":"thread/unsubscribe"'*) say "{\"id\":$id,\"result\":{\"status\":\"unsubscribed\"}}" ;;
    *'"method":"turn/steer"'*) ` + steerStub + ` ;;
    *'"method":"turn/interrupt"'*) say "{\"id\":$id,\"result\":{}}"; say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"interrupted"}}}' ;;
  esac
done
`
}

const (
	staleResume = `say "{\"id\":$id,\"error\":{\"code\":-32600,\"message\":\"no rollout found for thread id dead-thread\"}}"`
	turnBegun   = `say "{\"id\":$id,\"result\":{\"turn\":{\"id\":\"u1\"}}}"
`
	// The steered message is read, then the turn answers.
	steerStub = `say "{\"id\":$id,\"result\":{\"turnId\":\"u1\"}}"
      say '{"method":"item/started","params":{"threadId":"fresh-thread","item":{"type":"userMessage","id":"m","clientId":"77"}}}'
      say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"userMessage","id":"m","clientId":"77"}}}'
      say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"agentMessage","id":"a","text":"steered answer"}}}'
      say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}'`
)

// resumeAs resumes to the given thread.
func resumeAs(thread string) string {
	return `say "{\"id\":$id,\"result\":{\"thread\":{\"id\":\"` + thread + `\"}}}"`
}

// answerOn completes a turn on thread with one message.
func answerOn(thread, text string) string {
	return turnBegun + `say '{"method":"item/completed","params":{"threadId":"` + thread + `","item":{"type":"agentMessage","id":"a","text":"` + text + `"}}}'
say '{"method":"turn/completed","params":{"threadId":"` + thread + `","turn":{"id":"u1","status":"completed"}}}'`
}

func appRequest(session string) *openai.ChatCompletionRequest {
	return &openai.ChatCompletionRequest{SessionID: session, Messages: []openai.ChatMessage{
		{Role: "system", Content: json.RawMessage(`"RULES-MARKER"`)},
		{Role: "user", Content: json.RawMessage(`"hi"`)},
	}}
}

func runApp(t *testing.T, script string, req *openai.ChatCompletionRequest) string {
	t.Helper()
	withSessionState(t)
	dir := fakeCodex(t, script)
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), buildCodexInput(req, "codex/m", "", ""), "r", 1, "m", true, dir, req.EnvVars, req.SessionID, nil)
	return rec.Body.String()
}

func TestAppTurnTranslatesItems(t *testing.T) {
	applog := filepath.Join(t.TempDir(), "app.log")
	t.Setenv("APPLOG", applog)
	turn := turnBegun + `
say '{"id":"q1","method":"mcpServer/elicitation/request","params":{"threadId":"fresh-thread"}}'
say '{"id":9,"method":"item/tool/requestUserInput","params":{"threadId":"fresh-thread"}}'
say '{"method":"item/started","params":{"threadId":"fresh-thread","item":{"type":"commandExecution","id":"c","command":"/bin/sh -lc ls","status":"inProgress"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"commandExecution","id":"c","command":"/bin/sh -lc ls","status":"completed","exitCode":0,"aggregatedOutput":"OUTPUT-MARKER"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"mcpToolCall","id":"t","server":"srv","tool":"find","arguments":{"q":1},"status":"completed"}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"fileChange","id":"f","changes":[{"path":"/w/a.txt","kind":{"type":"add"},"diff":"DIFF-MARKER"}],"status":"completed"}}}'
say '{"method":"turn/plan/updated","params":{"threadId":"fresh-thread","plan":[{"step":"one","status":"completed"},{"step":"two","status":"inProgress"}]}}'
say '{"method":"error","params":{"threadId":"fresh-thread","willRetry":true,"error":{"message":"RETRY-MARKER"}}}'
say '{"method":"item/completed","params":{"threadId":"child","item":{"type":"agentMessage","id":"x","text":"CHILD-MARKER"}}}'
say '{"method":"turn/completed","params":{"threadId":"child","turn":{"id":"cu","status":"completed"}}}'
say '{"method":"thread/tokenUsage/updated","params":{"threadId":"fresh-thread","tokenUsage":{"total":{"inputTokens":30,"cachedInputTokens":10,"outputTokens":5}}}}'
say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"agentMessage","id":"a","text":"MAIN-MARKER"}}}'
say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}'`
	req := appRequest("s-items")
	req.Effort = "low"
	req.PermissionMode = "read-only"
	body := runApp(t, appServerStub("", turn), req)
	for _, want := range []string{"MAIN-MARKER", "OUTPUT-MARKER", `"name":"mcp__srv__find"`, `\"path\":\"/w/a.txt\"`, `"text":"two","status":"in_progress"`, `"finish_reason":"stop"`, `"completion_tokens":5`} {
		if !strings.Contains(body, want) {
			t.Errorf("missing %s in:\n%s", want, body)
		}
	}
	for _, leak := range []string{"CHILD-MARKER", "DIFF-MARKER", "RETRY-MARKER", "没有跑完"} {
		if strings.Contains(body, leak) {
			t.Errorf("unexpected %s", leak)
		}
	}
	if threads.Get("s-items") != "fresh-thread" {
		t.Errorf("binding = %q", threads.Get("s-items"))
	}
	data, _ := os.ReadFile(applog)
	args, requests, _ := strings.Cut(string(data), "\n")
	if args != "ARGS app-server ENV " {
		t.Errorf("args = %s", args)
	}
	for _, want := range []string{`"developerInstructions":"RULES-MARKER"`, `"sandbox":"read-only"`, `"approvalPolicy":"never"`, `"model":"m"`, `"effort":"low"`, `{"id":"q1","result":{"action":"cancel"}}`, `{"id":9,"error":`} {
		if !strings.Contains(requests, want) {
			t.Errorf("missing %s in requests:\n%s", want, requests)
		}
	}
}

func TestAppTurnFailureIsReportedOnce(t *testing.T) {
	body := runApp(t, appServerStub("", turnBegun+`
say '{"method":"error","params":{"threadId":"fresh-thread","willRetry":false,"error":{"message":"You hit your usage limit."}}}'
say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"You hit your usage limit."}}}}'`), appRequest("s-fail"))
	if strings.Count(body, "[codex error] You hit your usage limit.") != 1 || !strings.Contains(body, `"finish_reason":"error"`) {
		t.Fatal(body)
	}
}

func TestAppServerExitMidTurnIsIncomplete(t *testing.T) {
	body := runApp(t, appServerStub("", turnBegun+"exit 3"), appRequest("s-exit"))
	if !strings.Contains(body, "incomplete_result") {
		t.Fatal(body)
	}
}

func TestManagedAssistantIsClosedInAndNotKept(t *testing.T) {
	req := appRequest("s")
	req.EnvVars = map[string]string{"COREMAN_PLATFORM_USER_ID": "u"}
	if app := buildCodexInput(req, "m", "", "").App; app.Scope == "" || app.Config["web_search"] != nil {
		t.Fatalf("ordinary turn: %+v", app)
	}
	req.ManagedAssistant = true
	app := buildCodexInput(req, "m", "", "").App
	if app.Scope != "" || app.Config["web_search"] != "disabled" {
		t.Fatalf("managed turn: %+v", app)
	}
	for _, feature := range []string{"hooks", "plugins", "apps"} {
		if app.Config["features."+feature] != false {
			t.Fatalf("%s: %+v", feature, app.Config)
		}
	}
}

func postSteer(session, id, text string) *httptest.ResponseRecorder {
	return postSteerBody(map[string]any{"session_id": session, "steer_id": id, "text": text})
}

func postSteerBody(steer map[string]any) *httptest.ResponseRecorder {
	body, _ := json.Marshal(steer)
	rec := httptest.NewRecorder()
	steerHandler(rec, httptest.NewRequest("POST", "/steer", strings.NewReader(string(body))))
	return rec
}

func waitTurn(t *testing.T, session string) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		appRunsMu.Lock()
		run := appTurns[session]
		appRunsMu.Unlock()
		if run != nil {
			return
		}
	}
	t.Fatal("turn never opened to steering")
}

func TestSteerReachesTheRunningTurn(t *testing.T) {
	applog := filepath.Join(t.TempDir(), "app.log")
	t.Setenv("APPLOG", applog)
	if rec := postSteer("s-steer", "77", "x"); rec.Code != http.StatusNotFound {
		t.Fatalf("no turn yet: %d", rec.Code)
	}
	done := make(chan string)
	withSessionState(t)
	dir := fakeCodex(t, appServerStub("", turnBegun))
	go func() {
		rec := httptest.NewRecorder()
		handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), buildCodexInput(appRequest("s-steer"), "m", "", ""), "r", 1, "m", false, dir, nil, "s-steer", nil)
		done <- rec.Body.String()
	}()
	waitTurn(t, "s-steer")
	if rec := postSteerBody(map[string]any{"session_id": "s-steer", "steer_id": "77", "content": []map[string]any{
		{"type": "text", "text": "make it red"},
		{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,eA=="}},
		{"type": "file_url", "file_url": map[string]string{"url": "data:text/plain;base64,aGk=", "filename": "a.txt"}},
	}}); rec.Code != http.StatusOK {
		t.Fatalf("steer: %d %s", rec.Code, rec.Body.String())
	}
	body := <-done
	if strings.Count(body, `"x_runtime":{"steered":"77"}`) != 1 || strings.Index(body, `"steered":"77"`) > strings.Index(body, "steered answer") {
		t.Fatal(body)
	}
	if rec := postSteer("s-steer", "78", "late"); rec.Code != http.StatusNotFound {
		t.Fatalf("turn over: %d", rec.Code)
	}
	data, _ := os.ReadFile(applog)
	for _, want := range []string{`"expectedTurnId":"u1"`, "make it red", `[File: ` + filepath.Join(dir, ".relay_uploads", "s-steer"), `"type":"localImage"`} {
		if !strings.Contains(string(data), want) {
			t.Fatalf("no %q in %s", want, data)
		}
	}
}

// Leaving the stream interrupts the turn, collects its usage and ends the child.
func TestDisconnectInterruptsTheTurn(t *testing.T) {
	applog := filepath.Join(t.TempDir(), "app.log")
	t.Setenv("APPLOG", applog)
	withSessionState(t)
	dir := fakeCodex(t, appServerStub("", turnBegun))
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		handleStreamResponse(httptest.NewRecorder(), httptest.NewRequest("POST", "/", nil).WithContext(ctx), buildCodexInput(appRequest("s-stop"), "m", "", ""), "r", 1, "m", false, dir, nil, "s-stop", nil)
		close(done)
	}()
	waitTurn(t, "s-stop")
	cancel()
	select {
	case <-done:
	case <-time.After(6 * time.Second):
		t.Fatal("the turn did not end")
	}
	data, _ := os.ReadFile(applog)
	if !strings.Contains(string(data), `"method":"turn/interrupt"`) {
		t.Fatal(string(data))
	}
	appRunsMu.Lock()
	defer appRunsMu.Unlock()
	if len(appRuns) != 0 || len(appTurns) != 0 {
		t.Fatal("run left behind")
	}
}

// A retry notice of a personal turn is logged without its text.
func TestAppTurnPersonalRetryIsNotLogged(t *testing.T) {
	for _, private := range []bool{true, false} {
		var output bytes.Buffer
		old := log.Writer()
		log.SetOutput(&output)
		req := appRequest("s-retry")
		if private {
			req.EnvVars = personalEnv("single")
		}
		runApp(t, appServerStub("", turnBegun+`
say '{"method":"error","params":{"threadId":"fresh-thread","willRetry":true,"error":{"message":"RETRY-MARKER"}}}'
say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"completed"}}}'`), req)
		log.SetOutput(old)
		if got := output.String(); !strings.Contains(got, "[CODEX RETRY]") || strings.Contains(got, "RETRY-MARKER") == private {
			t.Fatalf("private=%v log:\n%s", private, got)
		}
	}
}

// The platform tells a refusal by the model's safety policy from a broken model
// by Codex's own category, not by the wording.
func TestFailedAppTurnCarriesTheErrorCategory(t *testing.T) {
	failed := func(info string) string {
		return runApp(t, appServerStub("", turnBegun+`say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"FLAGGED"`+info+`}}}}'`), appRequest("s-info"))
	}
	if body := failed(`,"codexErrorInfo":"cyberPolicy"`); !strings.Contains(body, "[codex error] FLAGGED") || !strings.Contains(body, `"x_codex_error_info":"cyberPolicy"`) {
		t.Errorf("category missing in:\n%s", body)
	}
	for _, info := range []string{"", `,"codexErrorInfo":null`, `,"codexErrorInfo":{"httpConnectionFailed":{"httpStatusCode":502}}`} {
		if body := failed(info); !strings.Contains(body, "[codex error] FLAGGED") || strings.Contains(body, "x_codex_error_info") {
			t.Errorf("%s: unexpected stream:\n%s", info, body)
		}
	}
}
