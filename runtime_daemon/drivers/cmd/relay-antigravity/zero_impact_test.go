package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// Zero-impact: a request without max_context_tokens (omitted or 0) produces
// the exact same agy ACP argv, environment and session/config requests as
// before the context-limit feature.
func TestUnsetMaxContextTokensLeavesAntigravityTurnUnchanged(t *testing.T) {
	f := newFake(t, "ok")
	work := t.TempDir()

	// Snapshot the requests of one turn, resetting the bound session and log
	// between the omitted and explicit-0 runs so both start fresh.
	run := func(max any) []received {
		t.Helper()
		if err := os.WriteFile(f.log, nil, 0600); err != nil {
			t.Fatal(err)
		}
		bindings = newSessionMap(sessionStore.AbsDir())
		_ = os.Remove(filepath.Join(sessionStore.AbsDir(), "s-zero-impact", "antigravity_session.txt"))
		body := map[string]any{
			"model":       "antigravity/gemini-4-neon",
			"effort":      "high",
			"stream":      true,
			"session_id":  "s-zero-impact",
			"working_dir": work,
			"env_vars":    map[string]string{"PROBE_VAR": "from-bot"},
			"messages":    []map[string]any{{"role": "system", "content": "Be brief."}, {"role": "user", "content": "list files"}},
		}
		if max != nil {
			body["max_context_tokens"] = max
		}
		rec := post(t, body)
		if rec.Code != 200 {
			t.Fatalf("status = %d: %s", rec.Code, rec.Body.String())
		}
		return f.requests()
	}

	omitted := run(nil)
	zero := run(0)
	if len(omitted) == 0 {
		t.Fatal("no requests recorded for agy")
	}
	if !reflect.DeepEqual(omitted, zero) {
		a, _ := json.Marshal(omitted)
		b, _ := json.Marshal(zero)
		t.Fatalf("max_context_tokens=0 changed agy requests:\nomitted: %s\nzero: %s", a, b)
	}
	// argv and probe env are part of the recorded request.
	if len(omitted[0].Argv) == 0 || omitted[0].Argv[0] != "acp" {
		t.Fatalf("argv = %v", omitted[0].Argv)
	}
	if !bytes.Equal([]byte(omitted[0].Probe), []byte("from-bot")) {
		t.Fatalf("probe env = %q", omitted[0].Probe)
	}
}
