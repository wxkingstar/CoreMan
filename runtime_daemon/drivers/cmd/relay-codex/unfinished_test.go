package main

import (
	"net/http/httptest"
	"strings"
	"testing"
)

// Shapes from codex-cli 0.167.2: a command that outlasts its first wait is
// started and never completed before turn.completed; exec then kills it.
const unfinishedTurn = `/bin/cat >/dev/null
echo '{"type":"thread.started","thread_id":"t-1"}'
echo '{"type":"item.started","item":{"id":"c1","type":"command_execution","command":"/bin/zsh -lc pwd","aggregated_output":"","status":"in_progress"}}'
echo '{"type":"item.completed","item":{"id":"c1","type":"command_execution","command":"/bin/zsh -lc pwd","aggregated_output":"/tmp","exit_code":0,"status":"completed"}}'
echo '{"type":"item.started","item":{"id":"c2","type":"command_execution","command":"/bin/zsh -lc '\''sleep 40; echo BGDONE > bg.txt'\''","aggregated_output":"","status":"in_progress"}}'
echo '{"type":"item.completed","item":{"id":"m1","type":"agent_message","text":"started"}}'
echo '{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":2}}'
`

func TestTurnEndingWithARunningCommandSaysItWasStopped(t *testing.T) {
	dir := fakeCodex(t, unfinishedTurn)
	withSessionState(t)
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), codexInput{}, "r", 1, "m", false, dir, nil, "unfinished", nil)
	body := rec.Body.String()
	if !strings.Contains(body, "这一轮结束时还有 1 个命令没有跑完") || !strings.Contains(body, "sleep 40; echo BGDONE") {
		t.Fatalf("missing stop notice:\n%s", body)
	}
	if strings.Contains(body, "zsh -lc pwd`") {
		t.Fatalf("a finished command was listed:\n%s", body)
	}
	if strings.Index(body, "started") > strings.Index(body, "命令没有跑完") {
		t.Fatalf("notice must follow the answer:\n%s", body)
	}

	rec = httptest.NewRecorder()
	handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), codexInput{}, "r", 1, "m", dir, nil, "unfinished-ns", nil)
	if !strings.Contains(rec.Body.String(), "命令没有跑完") {
		t.Fatalf("non-stream reply missing the notice:\n%s", rec.Body.String())
	}
}

func TestTurnWithEveryCommandFinishedAddsNothing(t *testing.T) {
	u := newUnfinishedCommands()
	u.observe(codexEvent{Type: "item.started", Item: &codexItem{ID: "a", Type: "command_execution", Command: "ls", Status: "in_progress"}})
	u.observe(codexEvent{Type: "item.completed", Item: &codexItem{ID: "a", Type: "command_execution", Command: "ls", Status: "completed"}})
	u.observe(codexEvent{Type: "item.started", Item: &codexItem{ID: "b", Type: "mcp_tool_call", Status: "in_progress"}})
	if got := u.notice(); got != "" {
		t.Fatalf("notice = %q", got)
	}
}
