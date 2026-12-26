package main

import (
	"context"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// longLine is a line of this many bytes from the fake codex.
func longLine(bytes int) string {
	return fmt.Sprintf(`/usr/bin/head -c %d /dev/zero
echo
`, bytes)
}

func streamInTime(t *testing.T, input codexInput, dir, session string) string {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil).WithContext(ctx), input, "r", 1, "m", false, dir, nil, session, nil)
	if ctx.Err() != nil {
		t.Fatal("the turn did not end by itself")
	}
	return rec.Body.String()
}

func TestExecLargeLineDoesNotEndTheTurn(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, longLine(9<<20)+`echo '{"type":"item.completed","item":{"type":"agent_message","text":"the answer"}}'
echo '{"type":"turn.completed"}'
`)
	if body := streamInTime(t, codexInput{}, dir, ""); !strings.Contains(body, "the answer") || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatalf("%.500s", body)
	}
}

func TestExecUnreadableLineFailsTheTurnWithTheReason(t *testing.T) {
	withSessionState(t)
	dir := fakeCodex(t, `echo '{"type":"thread.started","thread_id":"t"}'
`+longLine(65<<20)+`echo '{"type":"turn.completed"}'
`)
	if body := streamInTime(t, codexInput{}, dir, ""); !strings.Contains(body, "a line of its output was over 64 MB") {
		t.Fatalf("%.500s", body)
	}
}

// app-server stays alive after the line, so only the driver can end the turn.
func TestAppServerUnreadableLineFailsTheTurnWithTheReason(t *testing.T) {
	b := newWarmBench(t, "", turnBegun+longLine(65<<20)+answerOn("fresh-thread", "lost"))
	input := buildCodexInput(appRequest("s"), "gpt", "", "")
	if body := streamInTime(t, input, b.dir, "s"); !strings.Contains(body, "a line of its output was over 64 MB") {
		t.Fatalf("%.500s", body)
	}
	if len(kept()) != 0 {
		t.Fatal("a process whose output is lost must not serve another turn")
	}
}
