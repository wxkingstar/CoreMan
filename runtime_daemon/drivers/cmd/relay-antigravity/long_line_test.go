package main

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

// changeAgy edits the fake CLI of this test.
func changeAgy(t *testing.T, old, new string) {
	t.Helper()
	if strings.Count(fakeAgy, old) != 1 {
		t.Fatalf("the fake CLI does not have %q once", old)
	}
	if err := os.WriteFile(agyBinary, []byte(strings.Replace(fakeAgy, old, new, 1)), 0700); err != nil {
		t.Fatal(err)
	}
}

func TestUnreadableLineFailsTheTurnWithTheReason(t *testing.T) {
	newFake(t, "ok")
	changeAgy(t, `rawOutput={"output": "a.txt\n", "exit_code": 0}`, `rawOutput={"output": "x" * (65 << 20), "exit_code": 0}`)
	raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(string(raw))).WithContext(ctx))
	if ctx.Err() != nil {
		t.Fatal("the turn did not end by itself")
	}
	if body := rec.Body.String(); !strings.Contains(body, "a line of its output was over 64 MB") {
		t.Fatalf("%.500s", body)
	}
}
