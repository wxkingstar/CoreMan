package main

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"
)

func (e *liveEnv) steer(sessionID, steerID, text string) int {
	e.t.Helper()
	resp := e.post(context.Background(), "/steer", []byte(fmt.Sprintf(`{"session_id":%q,"steer_id":%q,"text":%q}`, sessionID, steerID, text)))
	resp.Body.Close()
	return resp.StatusCode
}

// A message the running turn takes in is reported read and changes nothing
// else about the turn.
func TestSteerIsReadInTheRunningTurn(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-steer", "u1", "hang on", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	for range 2 { // the same id is written once
		if code := e.steer("sess-steer", "42", "this month only"); code != http.StatusOK {
			t.Fatalf("steer status %d", code)
		}
	}
	body := chat.rest(5 * time.Second)
	read, absorbed := strings.Index(body, `"x_runtime":{"steered":"42"}`), strings.Index(body, "absorbed:this month only")
	if read < 0 || absorbed < read || strings.Count(body, `"finish_reason":"stop"`) != 1 || strings.Count(body, "steered") != 1 {
		t.Fatalf("steered turn:\n%s", body)
	}
	if n := strings.Count(e.stdinLog(), "this month only"); n != 1 || e.launches() != 1 {
		t.Fatalf("written %d time(s), launches=%d", n, e.launches())
	}
	if code := e.steer("sess-steer", "43", "too late"); code != http.StatusNotFound {
		t.Fatalf("steer after the turn: status %d, want 404", code)
	}
}

// A message the turn ended without gets one more turn from the CLI: both make
// up one reply, with one finish and the usage of both.
func TestSteerUnreadAtTheResultContinuesTheReply(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-late", "u1", "busy", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	e.steer("sess-late", "1", "hang second")
	waitFor(t, "the message", func() bool { return strings.Contains(e.stdinLog(), "hang second") })
	time.Sleep(100 * time.Millisecond)
	e.touch("go")
	chat.until("reply:hang second", 5*time.Second)
	// The turn the CLI went on with takes messages too.
	if code := e.steer("sess-late", "2", "third"); code != http.StatusOK {
		t.Fatalf("steer into the follow-up turn: status %d", code)
	}
	chat.rest(5 * time.Second)
	body := strings.Join(chat.seen, "\n")
	for _, want := range []string{`"steered":"1"`, `"steered":"2"`, "absorbed:third", `"completion_tokens":20`} {
		if !strings.Contains(body, want) {
			t.Fatalf("missing %s:\n%s", want, body)
		}
	}
	if strings.Count(body, `"finish_reason":"stop"`) != 1 || strings.Count(body, `"usage":{`) != 1 || strings.Count(body, "data: [DONE]") != 1 {
		t.Fatalf("the reply must end once:\n%s", body)
	}
	if lookupLive("sess-late") != nil || e.launches() != 1 {
		t.Fatalf("launches=%d", e.launches())
	}
}

// With background tasks running, the background phase starts only after the
// message was answered.
func TestSteerBeforeTheBackgroundPhase(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-bg", "u1", "spawn busy", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	e.steer("sess-bg", "7", "one more thing")
	time.Sleep(200 * time.Millisecond)
	e.touch("go")
	body := chat.rest(5 * time.Second)
	if bg, answered := strings.Index(body, `"background":{`), strings.Index(body, "reply:one more thing"); answered < 0 || bg < answered {
		t.Fatalf("background phase:\n%s", body)
	}
	// No turn is running: nothing would report the message as read.
	if code := e.steer("sess-bg", "8", "hello"); code != http.StatusNotFound {
		t.Fatalf("steer in the background phase: status %d, want 404", code)
	}

	// A chat that joined the process is a turn again.
	joined := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-bg", "u1", "hang now", deadlineIn(time.Hour), nil))
	joined.until("reply:", 5*time.Second)
	if code := e.steer("sess-bg", "9", "and this"); code != http.StatusOK {
		t.Fatalf("steer into a joined turn: status %d", code)
	}
	if body := joined.rest(5 * time.Second); !strings.Contains(body, `"steered":"9"`) || !strings.Contains(body, "absorbed:and this") {
		t.Fatalf("joined turn:\n%s", body)
	}
}

// Without a deadline the turn takes messages too, but has no background phase:
// its result closes stdin whatever still runs.
func TestSteerWithoutABackgroundPhase(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-plain", "", "spawn busy", 0, nil))
	chat.until("reply:", 5*time.Second)
	if code := e.steer("sess-plain", "7", "one more thing"); code != http.StatusOK {
		t.Fatalf("steer: status %d", code)
	}
	time.Sleep(200 * time.Millisecond)
	e.touch("go")
	chat.rest(5 * time.Second)
	body := strings.Join(chat.seen, "\n")
	if !strings.Contains(body, `"steered":"7"`) || !strings.Contains(body, "reply:one more thing") || strings.Contains(body, `"background`) {
		t.Fatalf("turn:\n%s", body)
	}
	if lookupLive("sess-plain") != nil {
		t.Fatal("the process must not outlive the turn")
	}
}

// Stopping withdraws what the model has not read: the CLI must not start over
// with it.
func TestStopWithdrawsUnreadSteers(t *testing.T) {
	e := newLiveEnv(t)
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	chat := e.stream(ctx, "/v1/chat/completions", chatBody("sess-stop", "u1", "spawn busy", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	e.steer("sess-stop", "1", "never mind")
	waitFor(t, "the message", func() bool { return strings.Contains(e.stdinLog(), "never mind") })
	stop()
	waitFor(t, "the interrupt", func() bool { return strings.Contains(e.stdinLog(), `"subtype":"interrupt"`) })
	log := e.stdinLog()
	if w := strings.Index(log, `"subtype":"cancel_async_message"`); w < 0 || w > strings.Index(log, `"subtype":"interrupt"`) {
		t.Fatalf("unread message not withdrawn first:\n%s", log)
	}
	waitFor(t, "the turn to go away", func() bool { return e.steer("sess-stop", "2", "x") == http.StatusNotFound })
}

func TestSteerRefusesMalformedAndUnknown(t *testing.T) {
	e := newLiveEnv(t)
	if code := e.steer("sess-x", "1", ""); code != http.StatusBadRequest {
		t.Fatalf("empty text: status %d", code)
	}
	if code := e.steer("sess-x", "1", "hi"); code != http.StatusNotFound {
		t.Fatalf("unknown session: status %d", code)
	}
}

// Images go in natively and files as paths, as in a turn's own message.
func TestSteerCarriesAttachments(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-att", "u1", "hang on", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	resp := e.post(context.Background(), "/steer", []byte(`{"session_id":"sess-att","steer_id":"5","content":[
		{"type":"text","text":"see these"},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,eA=="}},
		{"type":"file_url","file_url":{"url":"data:text/plain;base64,aGk=","filename":"a.txt"}}]}`))
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("steer status %d", resp.StatusCode)
	}
	chat.rest(5 * time.Second)
	in := e.stdinLog()
	for _, want := range []string{"see these", "[File: ", `"data":"eA=="`, "[Image file: "} {
		if !strings.Contains(in, want) {
			t.Fatalf("no %q in\n%s", want, in)
		}
	}
}
