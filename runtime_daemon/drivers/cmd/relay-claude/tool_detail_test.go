package main

import (
	"strings"
	"testing"
	"unicode/utf8"
)

func TestStreamedBashStartCarriesDescriptionAndCommand(t *testing.T) {
	calls := translatedCalls(t,
		`{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Bash"}}}`,
		`{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"command\":\"gh run watch 42\",\"description\":\"Wait for CI\\nto finish\"}"}}}`,
		`{"type":"stream_event","event":{"type":"content_block_stop","index":0}}`,
		`{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"gh run watch 42"}}]}}`,
	)
	if len(calls) != 1 {
		t.Fatalf("want exactly one start, got %+v", calls)
	}
	if calls[0].Summary != "Wait for CI" || !strings.Contains(calls[0].Function.Arguments, "gh run watch 42") {
		t.Fatalf("start lacks summary/command: %+v", calls[0])
	}
}

func TestStreamedStartWaitsForArguments(t *testing.T) {
	calls := translatedCalls(t,
		`{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Read"}}}`,
	)
	if len(calls) != 0 {
		t.Fatalf("start must wait for the block stop: %+v", calls)
	}
}

func TestNonBashToolsHaveNoSummary(t *testing.T) {
	if summary, args := toolCallDetail("Read", []byte(`{"file_path":"/tmp/x","description":"d"}`)); summary != "" || args != "" {
		t.Fatalf("got %q %q", summary, args)
	}
	long := strings.Repeat("x", 200)
	summary, _ := toolCallDetail("Bash", []byte(`{"command":"ls","description":"`+long+`"}`))
	if len([]rune(summary)) != 80 || !strings.HasSuffix(summary, "…") {
		t.Fatalf("summary not capped: %q", summary)
	}
}

func TestToolStartCarriesTheTargetOfNonBashTools(t *testing.T) {
	calls := translatedCalls(t,
		`{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Edit"}}}`,
		`{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"file_path\":\"docs/guide.md\",\"old_string\":\"a\",\"new_string\":\"b\"}"}}}`,
		`{"type":"stream_event","event":{"type":"content_block_stop","index":0}}`,
		`{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t2","name":"Bash","input":{"command":"ls"}}]}}`,
	)
	if len(calls) != 2 {
		t.Fatalf("want two starts, got %+v", calls)
	}
	if calls[0].Target != "docs/guide.md" || calls[0].Function.Arguments != "" {
		t.Fatalf("Edit start lacks its target or leaks its input: %+v", calls[0])
	}
	// Bash keeps travelling in the arguments, as before.
	if calls[1].Target != "" || !strings.Contains(calls[1].Function.Arguments, "ls") {
		t.Fatalf("Bash start changed: %+v", calls[1])
	}
}

func TestToolCallTargetPicksOneShortField(t *testing.T) {
	cases := []struct{ name, input, want string }{
		{"Read", `{"file_path":"/work/a.py","limit":20}`, "/work/a.py"},
		{"Grep", `{"pattern":"TODO","path":"src"}`, "TODO"},
		{"Glob", `{"path":"src"}`, "src"},
		{"WebFetch", `{"url":"https://example.com/docs","prompt":"summarize"}`, "https://example.com/docs"},
		{"WebSearch", `{"query":"alembic add column\nsecond line"}`, "alembic add column"},
		{"NotebookEdit", `{"notebook_path":"n.ipynb","new_source":"x"}`, "n.ipynb"},
		{"Bash", `{"command":"ls","path":"x"}`, ""},
		{"Task", `{"description":"d","prompt":"p"}`, ""},
		{"Read", `{"file_path":7}`, ""},
		{"Read", `not json`, ""},
		{"Read", ``, ""},
	}
	for _, c := range cases {
		if got := toolCallTarget(c.name, []byte(c.input)); got != c.want {
			t.Fatalf("%s %s: got %q, want %q", c.name, c.input, got, c.want)
		}
	}
	long := toolCallTarget("Read", []byte(`{"file_path":"`+strings.Repeat("好", 400)+`"}`))
	if len(long) > toolTargetBytes || len(long) < toolTargetBytes-3 || !utf8.ValidString(long) {
		t.Fatalf("target not capped on a rune boundary: %d bytes", len(long))
	}
}
