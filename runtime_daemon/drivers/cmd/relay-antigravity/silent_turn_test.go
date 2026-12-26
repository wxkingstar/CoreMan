package main

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// silentAgy says one thing, then nothing until $FAKE_SPEAK exists.
const silentAgy = `#!/usr/bin/env python3
import json, os, sys, time

def out(msg):
    sys.stdout.write(json.dumps(msg) + "\n"); sys.stdout.flush()

def say(sid, text):
    out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})

for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("id") is None:
        continue
    result = {}
    if msg["method"] == "session/new":
        result = {"sessionId": "aaaaaaaa-0000-4000-8000-000000000001"}
    elif msg["method"] == "session/prompt":
        say(msg["params"]["sessionId"], "building")
        while not os.path.exists(os.environ["FAKE_SPEAK"]):
            time.sleep(0.05)
        say(msg["params"]["sessionId"], " built")
        result = {"stopReason": "end_turn"}
    out({"jsonrpc": "2.0", "id": msg["id"], "result": result})
`

// The platform and the node agent drop a stream after 120 silent seconds, so a
// long build only survives on keepalives. This waits for a real one, about 30
// seconds; the CLI stays silent until it was seen.
func TestSilentAntigravityKeepsTheStreamOpen(t *testing.T) {
	newFake(t, "ok")
	if err := os.WriteFile(agyBinary, []byte(silentAgy), 0700); err != nil {
		t.Fatal(err)
	}
	speak := filepath.Join(t.TempDir(), "speak")
	t.Setenv("FAKE_SPEAK", speak)
	srv := httptest.NewServer(http.HandlerFunc(chatCompletionsHandler))
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("build it")})
	req, _ := http.NewRequestWithContext(ctx, "POST", srv.URL, strings.NewReader(string(raw)))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out strings.Builder
	for s := bufio.NewScanner(resp.Body); s.Scan(); {
		out.WriteString(s.Text() + "\n")
		if s.Text() == ": keepalive" {
			if !strings.Contains(out.String(), "building") {
				t.Error("nothing was said before the silence")
			}
			_ = os.WriteFile(speak, nil, 0600)
		}
	}
	if s := summarize(t, out.String()); !strings.Contains(out.String(), "\n: keepalive\n") || s.text != "building built" || s.finish != "stop" {
		t.Fatalf("%+v\n%s", s, out.String())
	}
}
