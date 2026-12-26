package main

import (
	"bytes"
	"log"
	"strings"
	"testing"
)

// A personal turn's failure text reaches the user, and the log only says what
// kind of failure it was.
func TestPersonalFailureTextStaysOutOfTheLog(t *testing.T) {
	personal := map[string]string{"COREMAN_PLATFORM": "feishu", "COREMAN_CHAT_TYPE": "single", "COREMAN_FEISHU_PERSONAL_URL": "https://example.test", "COREMAN_FEISHU_PERSONAL_TOKEN": "demo-token"}
	for _, c := range []struct {
		mode, text, label string
		env               map[string]string
		logged            bool
	}{
		{"stderr", "birthday plan", "incomplete_result", personal, false},
		{"stderr-option", "birthday plan", "incomplete_result", personal, false},
		{"auth", "Not logged in", "authentication_error", personal, false},
		{"stderr", "birthday plan", "incomplete_result", nil, true},
	} {
		t.Run(c.mode, func(t *testing.T) {
			newFake(t, c.mode)
			var output bytes.Buffer
			old := log.Writer()
			log.SetOutput(&output)
			defer log.SetOutput(old)
			rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "effort": "high", "env_vars": c.env, "messages": user("hi")})
			if s := summarize(t, rec.Body.String()); s.finish != "error" || (c.mode != "stderr-option" && !strings.Contains(s.text, c.text)) {
				t.Fatalf("the user must see the failure: %+v", s)
			}
			got := output.String()
			if strings.Contains(got, c.text) != c.logged || (c.mode != "stderr-option" && !strings.Contains(got, "[AGY ERROR] session_id=s1 "+c.label)) {
				t.Fatalf("log:\n%s", got)
			}
		})
	}
}
