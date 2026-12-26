package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"clawrelay-api/pkg/sessions"
)

// The session viewer has to show what the user got, failures included.
func TestSessionRecordKeepsWhatTheUserSaw(t *testing.T) {
	failed := `echo '{"type":"result","subtype":"success","is_error":true,"result":"usage limit reached"}'`
	whole := `echo '{"type":"assistant","message":{"content":[{"type":"text","text":"the whole answer"}]}}'
echo '{"type":"result","subtype":"success","result":"the whole answer"}'`
	cutOff := `echo '{"type":"user","message":{"content":[]}}'`
	const tools = `,"tools":[{"type":"function","function":{"name":"f","parameters":{}}}]`
	for name, tc := range map[string]struct{ script, extra, kind, shown string }{
		"failed result":             {failed, `,"stream":true`, "error", "usage limit reached"},
		"failed result, tools":      {failed, `,"stream":true` + tools, "error", "usage limit reached"},
		"answer in one piece":       {whole, `,"stream":true`, "response_delta", "the whole answer"},
		"answer in one, tools":      {whole, `,"stream":true` + tools, "response_delta", "the whole answer"},
		"does not start":            {"exit 1", `,"stream":true`, "error", "exit code 1"},
		"does not start, no stream": {"exit 1", "", "error", "exit code 1"},
		"cut off":                   {cutOff, `,"stream":true`, "error", "without a result event"},
		"cut off, tools":            {cutOff, `,"stream":true` + tools, "error", "without result"},
	} {
		t.Run(name, func(t *testing.T) {
			writeFakeClaude(t, tc.script+"\n")
			old := sessionStore
			sessionStore = sessions.New(t.TempDir())
			t.Cleanup(func() { sessionStore = old })
			rec := httptest.NewRecorder()
			chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
				strings.NewReader(`{"model":"m","session_id":"s","messages":[{"role":"user","content":"hi"}]`+tc.extra+`}`)))
			if !strings.Contains(rec.Body.String(), tc.shown) {
				t.Fatalf("the user did not get %q:\n%s", tc.shown, rec.Body)
			}
			events := sessionStore.Get("s").Events()
			recorded := 0
			for _, ev := range events {
				if ev.Type == tc.kind && strings.Contains(string(ev.Data), tc.shown) {
					recorded++
				}
			}
			if all, _ := json.Marshal(events); recorded != 1 || events[len(events)-1].Type != "response_done" {
				t.Fatalf("%q was recorded %d times:\n%s", tc.shown, recorded, all)
			}
		})
	}
}
