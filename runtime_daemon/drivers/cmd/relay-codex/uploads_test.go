package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// The original of an image sent in one turn is still on disk, at the path the
// thread remembers, when a later turn without attachments goes back to it.
func TestLaterTurnStillReadsAnEarlierAttachment(t *testing.T) {
	withSessionState(t)
	fakeCodex(t, strings.Replace(appServerStub(resumeAs("t-uploads"), turnBegun+`
for f in .relay_uploads/s-uploads/codex-img-*.png; do
  if [ -s "$f" ]; then found=ORIGINAL-READABLE; else found=ORIGINAL-MISSING; fi
done
say '{"method":"item/completed","params":{"threadId":"t-uploads","item":{"type":"agentMessage","id":"a","text":"'"$found"'"}}}'
say '{"method":"turn/completed","params":{"threadId":"t-uploads","turn":{"id":"u1","status":"completed"}}}'`), "fresh-thread", "t-uploads", 1))
	work := t.TempDir()
	turn := func(content any) string {
		body, err := json.Marshal(map[string]any{
			"model": "codex/gpt-6.2-sol", "stream": true, "session_id": "s-uploads", "working_dir": work,
			"messages": []map[string]any{{"role": "user", "content": content}},
		})
		if err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body))))
		return rec.Body.String()
	}
	image := map[string]any{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,eA=="}}
	for i, content := range []any{[]any{map[string]string{"type": "text", "text": "edit this"}, image}, "start over from the original"} {
		if got := turn(content); !strings.Contains(got, "ORIGINAL-READABLE") {
			t.Fatalf("turn %d: %s", i+1, got)
		}
	}
	if threads.Get("s-uploads") != "t-uploads" {
		t.Fatal("the second turn must resume the thread")
	}
}
