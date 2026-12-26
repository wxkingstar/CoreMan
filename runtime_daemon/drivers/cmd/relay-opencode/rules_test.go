package main

import (
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTurnWithoutASessionDoesNotRunWithoutItsRules(t *testing.T) {
	useGeneration(t, 2)
	withSessionState(t)
	t.Setenv(seatHomeEnv, t.TempDir())
	dir := fakeOpencode(t, `cat >/dev/null
echo ran > "$(dirname "$0")/ran"
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
	t.Setenv("TMPDIR", filepath.Join(t.TempDir(), "missing"))
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(
		`{"model":"opencode/opencode-go/m","stream":true,"messages":[{"role":"system","content":"RULES"},{"role":"user","content":"hi"}]}`)))
	if rec.Code != 500 || !strings.Contains(rec.Body.String(), "could not stage the platform rules") {
		t.Fatalf("code=%d\n%s", rec.Code, rec.Body)
	}
	if _, err := os.Stat(filepath.Join(dir, "ran")); err == nil {
		t.Fatal("opencode ran without its rules")
	}
}
