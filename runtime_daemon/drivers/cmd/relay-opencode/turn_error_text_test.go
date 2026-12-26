package main

import (
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// errorPrefix is what the platform's SSE parser recognizes a failed OpenCode
// turn by (OPENCODE_ERROR_MARKERS in coreman/core/relay/sse.py): these frames
// carry no x_relay_error, so the blank line and the tag are the only signal.
const errorPrefix = "\n\n[opencode error] "

// turnTexts runs one streamed turn and returns its non-empty content deltas
// and the finish reason.
func turnTexts(t *testing.T, sessionID string) (texts []string, finish string) {
	t.Helper()
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", false, "", nil, sessionID, nil)
	for _, c := range chunks(t, rec.Body.String()) {
		for _, choice := range c.Choices {
			if choice.FinishReason != nil {
				finish = *choice.FinishReason
			}
			if choice.Delta != nil && choice.Delta.ContentString() != "" {
				texts = append(texts, choice.Delta.ContentString())
			}
		}
	}
	return texts, finish
}

func TestErrorEventTextCarriesTheMarkerThePlatformReads(t *testing.T) {
	fakeOpencode(t, `/bin/cat >/dev/null
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"partial answer"}}'
echo '{"type":"error","sessionID":"ses_a","error":{"name":"APIError","data":{"message":"Go usage limit reached"}}}'
exit 1
`)
	withSessionState(t)
	texts, finish := turnTexts(t, "s")
	// The error is a delta of its own: text sharing it would be read as part of the error.
	if len(texts) != 2 || texts[0] != "partial answer" || texts[1] != errorPrefix+"Go usage limit reached" {
		t.Fatalf("texts=%q", texts)
	}
	if finish != "error" {
		t.Fatalf("finish=%q", finish)
	}
}

func TestSilentFailureTextCarriesTheMarkerThePlatformReads(t *testing.T) {
	old := apiErrorGrace
	apiErrorGrace = 50 * time.Millisecond
	t.Cleanup(func() { apiErrorGrace = old })
	withSessionState(t)
	root := t.TempDir()
	bindings = newSessionMap(root)
	// The binding file appears once the driver has taken the event in; an error
	// logged before that would count as already retried.
	fakeOpencode(t, fmt.Sprintf(`/bin/cat >/dev/null
echo '{"type":"text","sessionID":"ses_b","part":{"type":"text","text":"partial answer"}}'
n=0
while [ ! -s '%s' ] && [ $n -lt 500 ]; do n=$((n+1)); /bin/sleep 0.01; done
echo 'level=ERROR message="stream error" error.error="AI_APICallError: Free usage limit reached."' >&2
exec /bin/sleep 30
`, filepath.Join(root, "s", "opencode_session.txt")))
	texts, finish := turnTexts(t, "s")
	if len(texts) != 2 || texts[0] != "partial answer" || texts[1] != errorPrefix+"Free usage limit reached." {
		t.Fatalf("texts=%q", texts)
	}
	if finish != "error" {
		t.Fatalf("finish=%q", finish)
	}
}

// The next turn could not resume the conversation, so the turn is reported as
// failed even though the model answered; the answer itself still arrives, also
// when it is in the very event that revealed the session.
func TestLostSessionBindingIsReportedOnceAndKeepsTheAnswer(t *testing.T) {
	for name, opening := range map[string]string{
		"step first": `echo '{"type":"step_start","sessionID":"ses_c","part":{"type":"step-start"}}'`,
		"text first": "",
	} {
		t.Run(name, func(t *testing.T) {
			fakeOpencode(t, `/bin/cat >/dev/null
`+opening+`
echo '{"type":"text","sessionID":"ses_c","part":{"type":"text","text":"the answer"}}'
echo '{"type":"step_finish","sessionID":"ses_c","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
			withSessionState(t)
			// A file where the session directory belongs: the binding cannot be written, even as root.
			notADir := filepath.Join(t.TempDir(), "sessions")
			if err := os.WriteFile(notADir, nil, 0600); err != nil {
				t.Fatal(err)
			}
			bindings = newSessionMap(notADir)
			texts, finish := turnTexts(t, "s")
			if len(texts) != 2 || !strings.HasPrefix(texts[0], errorPrefix+"session persistence failed: ") || texts[1] != "the answer" {
				t.Fatalf("texts=%q", texts)
			}
			if finish != "error" {
				t.Fatalf("finish=%q", finish)
			}
		})
	}
}
