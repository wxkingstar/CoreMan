package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/sessions"
)

// totalsClaude resumes a conversation the way the CLI does: modelUsage is the
// total of the whole conversation so far, taken from $TOTAL, while the bare
// usage of 7 covers the main agent of this turn only. $MISSING lists the
// sessions it does not know. A turn asked to WAIT runs until it is stopped: by
// a signal, or by a line on stdin when it has a background TASK running.
const totalsClaude = `resumed=
while [ $# -gt 0 ]; do
  [ "$1" = --resume ] && resumed=$2
  shift
done
case " $MISSING " in
*" $resumed "*) echo "No conversation found with session ID: $resumed" >&2; exit 1 ;;
esac
finish() {
  echo '{"type":"result","subtype":"success","result":"ok","usage":{"input_tokens":7,"output_tokens":7},"modelUsage":{"m":{"inputTokens":'$TOTAL',"outputTokens":1}}}'
  exit 0
}
IFS= read -r message
case "$message" in *WAIT*) trap finish INT ;; esac # before the text the test waits for
echo '{"type":"system","subtype":"init"}'
case "$message" in
*TASK*) echo '{"type":"system","subtype":"task_started","task_id":"t1","description":"build","task_type":"local_bash","is_backgrounded":true}' ;;
esac
echo '{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}}'
case "$message" in
*TASK*) IFS= read -r stop ;;
*WAIT*) while :; do sleep 0.05; done ;;
esac
finish
`

func newTotalsEnv(t *testing.T) *liveEnv {
	t.Helper()
	writeFakeClaude(t, totalsClaude)
	withForkState(t)
	oldStore, oldStats := sessionStore, stats
	sessionStore, stats = sessions.New(t.TempDir()), openai.NewStats()
	srv := httptest.NewServer(http.HandlerFunc(chatCompletionsHandler))
	t.Cleanup(func() {
		srv.Close() // waits for the turns
		sessionStore, stats = oldStore, oldStats
	})
	return &liveEnv{t: t, srv: srv}
}

// totalsTurn is a chat request in a conversation that comes to total tokens.
func totalsTurn(sessionID, text string, total int, extra map[string]any) []byte {
	env := map[string]string{"TOTAL": fmt.Sprint(total)}
	if missing, ok := extra["missing"].(string); ok {
		env["MISSING"] = missing
	}
	body := map[string]any{
		"model": "m", "stream": true, "stream_options": map[string]bool{"include_usage": true},
		"session_id": sessionID, "env_vars": env,
		"messages": []map[string]string{{"role": "user", "content": text}},
	}
	for k, v := range extra {
		if k != "missing" {
			body[k] = v
		}
	}
	raw, _ := json.Marshal(body)
	return raw
}

// billed runs a turn to its end and returns the input tokens reported for it.
func (e *liveEnv) billed(body []byte) int {
	e.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	resp := e.post(ctx, "/v1/chat/completions", body)
	defer resp.Body.Close()
	var raw bytes.Buffer
	if _, err := raw.ReadFrom(resp.Body); err != nil {
		e.t.Fatalf("the turn did not end: %v\n%s", err, raw.String())
	}
	for _, line := range strings.Split(raw.String(), "\n") {
		var reply openai.ChatCompletionResponse
		if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &reply) == nil && reply.Usage != nil {
			return reply.Usage.PromptTokens
		}
	}
	e.t.Fatalf("no usage in the reply:\n%s", raw.String())
	return 0
}

// However the reply is asked for, a later turn of a conversation is billed for
// itself, not for the turns before it once more.
func TestLaterTurnIsBilledForItselfOnly(t *testing.T) {
	for name, extra := range map[string]map[string]any{
		"stream": nil,
		"stream with tools": {"tools": []map[string]any{{
			"type": "function", "function": map[string]any{"name": "lookup", "parameters": map[string]any{"type": "object"}},
		}}},
		"whole reply": {"stream": false},
	} {
		t.Run(name, func(t *testing.T) {
			e := newTotalsEnv(t)
			resetMeter("s1")
			if got := e.billed(totalsTurn("s1", "hi", 100, extra)); got != 100 {
				t.Errorf("first turn: %d tokens, want 100", got)
			}
			if got := e.billed(totalsTurn("s1", "again", 160, extra)); got != 60 {
				t.Errorf("second turn: %d tokens, want the 60 it added", got)
			}
		})
	}
}

// A stopped turn is billed when claude winds down: for itself, and the next
// turn does not pay for it again.
func TestStoppedTurnIsBilledOnce(t *testing.T) {
	for name, text := range map[string]string{"alone": "WAIT", "with a background task": "WAIT for the TASK"} {
		t.Run(name, func(t *testing.T) {
			e := newTotalsEnv(t)
			resetMeter("s1")
			e.billed(totalsTurn("s1", "hi", 100, nil))

			ctx, stop := context.WithCancel(context.Background())
			defer stop()
			e.stream(ctx, "/v1/chat/completions", totalsTurn("s1", text, 250, nil)).until(`"content":"ok"`, 5*time.Second)
			stop()

			// The session is free again only after the stopped turn has been billed.
			if got := e.billed(totalsTurn("s1", "again", 300, nil)); got != 50 {
				t.Errorf("the turn after the stop: %d tokens, want the 50 it added", got)
			}
			if got := stats.Snapshot().InputTokens; got != 300 {
				t.Errorf("the three turns together: %d tokens, want 300", got)
			}
		})
	}
}

// A topic that cannot be started the usual way still begins at the right
// count: at zero when it starts afresh, at the source's total when it carries
// on the group's conversation.
func TestTopicStartedAnotherWayIsBilledForItselfOnly(t *testing.T) {
	baseline := func(sessionID string, tokens int) {
		resumeMeter.store(sessionID, meterSnapshot{Models: map[string]claudeModelUsage{"m": {InputTokens: tokens}}})
	}
	for _, tc := range []struct {
		name    string
		before  func()
		missing string
		total   int
	}{
		{"the group's conversation is gone", func() { baseline("group", 30) }, "group", 100},
		{"the group never ran here", func() {}, "group", 100},
		{"the topic's own conversation is gone", func() { baseline("group", 900); baseline("topic", 30) }, "topic", 1000},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := newTotalsEnv(t)
			tc.before()
			if got := e.billed(totalsTurn("topic", "hi", tc.total, map[string]any{"fork_session_id": "group", "missing": tc.missing})); got != 100 {
				t.Errorf("first turn of the topic: %d tokens, want 100", got)
			}
		})
	}
}
