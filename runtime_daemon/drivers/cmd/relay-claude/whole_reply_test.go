package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/sessions"
)

// wholeReply is what the user reads of a streamed answer, and the failure told
// after it. The platform takes a text for a failure only when the same chunk
// carries the mark; without it the text is one more piece of the answer.
func wholeReply(body string) (answer, failure string) {
	for _, line := range strings.Split(body, "\n") {
		var chunk openai.ChatCompletionResponse
		if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &chunk) != nil {
			continue
		}
		for _, choice := range chunk.Choices {
			if choice.Delta == nil {
				continue
			}
			if chunk.XRelayError {
				failure += choice.Delta.ContentString()
			} else {
				answer += choice.Delta.ContentString()
			}
		}
	}
	return answer, failure
}

// Messages claude does not stream come in full only. They are the answer, also
// after it streamed its thinking or a tool call, and each of them counts.
func TestAnswerThatIsNotStreamedArrivesWhole(t *testing.T) {
	const (
		thinking = `{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Compare both plans."}}}`
		tool     = `{"type":"stream_event","event":{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"t1","name":"Read"}}}
{"type":"stream_event","event":{"type":"content_block_stop","index":1}}`
		planB = `{"type":"assistant","message":{"content":[{"type":"text","text":"Take plan B."}]}}`
		keepA = `{"type":"assistant","message":{"content":[{"type":"text","text":" Keep plan A ready."}]}}`
	)
	writeFakeClaude(t, `printf '%s\n' "$SAYS" '{"type":"result","subtype":"success"}'`)
	oldStore := sessionStore
	sessionStore = sessions.New(t.TempDir())
	t.Cleanup(func() { sessionStore = oldStore })
	for name, tc := range map[string]struct{ says, want string }{
		"after thinking":  {thinking + "\n" + planB, "Take plan B."},
		"after a tool":    {tool + "\n" + planB, "Take plan B."},
		"in two messages": {planB + "\n" + keepA, "Take plan B. Keep plan A ready."},
	} {
		for path, tools := range map[string]string{
			"stream":            `[]`,
			"stream with tools": `[{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]`,
		} {
			says, _ := json.Marshal(tc.says)
			rec := httptest.NewRecorder()
			chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(
				`{"model":"m","stream":true,"tools":`+tools+`,"env_vars":{"SAYS":`+string(says)+`},"messages":[{"role":"user","content":"Which plan?"}]}`)))
			if answer, failure := wholeReply(rec.Body.String()); answer != tc.want || failure != "" {
				t.Errorf("%s, %s: answer %q, failure %q, want %q", path, name, answer, failure, tc.want)
			}
		}
	}
}

// claude dies after it answered the first message and before it got to the one
// sent meanwhile: that one has no answer, so the reply must not look complete.
func TestCrashBeforeAnUnreadMessageIsAnsweredFailsTheReply(t *testing.T) {
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-unread", "u1", "busy", deadlineIn(time.Hour), nil))
	chat.until("reply:", 5*time.Second)
	if code := e.steer("sess-unread", "1", "one more thing"); code != http.StatusOK {
		t.Fatalf("steer status %d", code)
	}
	e.touch("crash") // taken up between two turns
	e.touch("go")
	body := chat.rest(5 * time.Second)
	if _, failure := wholeReply(body); !strings.Contains(failure, "incomplete_result") || !strings.HasSuffix(body, "data: [DONE]") {
		t.Fatalf("the asker was not told:\n%s", body)
	}
}
