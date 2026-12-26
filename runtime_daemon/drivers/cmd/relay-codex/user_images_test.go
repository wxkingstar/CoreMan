package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Codex looks at a picture only when it is an input of its own. Without it the
// turn still runs and answers as if nothing had been attached.
func TestPicturesOfAMessageReachCodex(t *testing.T) {
	applog := filepath.Join(t.TempDir(), "app.log")
	t.Setenv("APPLOG", applog)
	withSessionState(t)
	fakeCodex(t, appServerStub(resumeAs("fresh-thread"), answerOn("fresh-thread", "ANSWERED")))
	work := t.TempDir()
	// Only reached when a turn hangs: the driver then gives it up.
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	turns := []struct {
		text     string
		pictures []string
	}{
		{"compare these", []string{"PICTURE-ONE", "PICTURE-TWO"}}, // opens the thread
		{"and this one", []string{"PICTURE-THREE"}},               // resumes it
		{"", []string{"PICTURE-FOUR"}},
	}
	for _, turn := range turns {
		content := []map[string]any{}
		if turn.text != "" {
			content = append(content, map[string]any{"type": "text", "text": turn.text})
		}
		for _, data := range turn.pictures {
			url := "data:image/png;base64," + base64.StdEncoding.EncodeToString([]byte(data))
			content = append(content, map[string]any{"type": "image_url", "image_url": map[string]string{"url": url}})
		}
		body, err := json.Marshal(map[string]any{
			"model": "codex/m", "stream": true, "session_id": "s-pictures", "working_dir": work,
			"messages": []map[string]any{{"role": "user", "content": content}},
		})
		if err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body))).WithContext(ctx))
		if !strings.Contains(rec.Body.String(), "ANSWERED") {
			t.Fatalf("%q: %s", turn.text, rec.Body.String())
		}
	}

	data, err := os.ReadFile(applog)
	if err != nil {
		t.Fatal(err)
	}
	type item struct{ Type, Text, Path string }
	var inputs [][]item
	resumed := 0
	for _, line := range strings.Split(string(data), "\n") {
		var request struct {
			Method string
			Params struct{ Input []item }
		}
		if json.Unmarshal([]byte(line), &request) != nil {
			continue // the stub's own line about its arguments
		}
		switch request.Method {
		case "thread/resume":
			resumed++
		case "turn/start":
			inputs = append(inputs, request.Params.Input)
		}
	}
	if len(inputs) != len(turns) || resumed != len(turns)-1 {
		t.Fatalf("%d turns, %d resumed", len(inputs), resumed)
	}
	for i, turn := range turns {
		var text string
		var pictures []string
		for _, in := range inputs[i] {
			switch in.Type {
			case "text":
				text += in.Text
			case "localImage":
				picture, err := os.ReadFile(in.Path)
				if err != nil {
					t.Fatal(err)
				}
				pictures = append(pictures, string(picture))
			}
		}
		if !strings.Contains(text, turn.text) || strings.Join(pictures, " ") != strings.Join(turn.pictures, " ") {
			t.Errorf("turn %d: codex was given %q with %q", i+1, text, pictures)
		}
	}
}
