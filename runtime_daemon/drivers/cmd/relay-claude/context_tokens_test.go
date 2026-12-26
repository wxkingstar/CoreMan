package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/sessions"
)

func envValue(env []string, key string) (string, bool) {
	// Like execve, the last assignment for a key wins.
	v, ok := "", false
	for _, e := range env {
		if strings.HasPrefix(e, key+"=") {
			v, ok = strings.TrimPrefix(e, key+"="), true
		}
	}
	return v, ok
}

func TestStreamReportsLastAssistantContextTokens(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-ctx", 1, "m", "", identityMeter{}, "")
	for _, line := range []string{
		`{"type":"assistant","message":{"usage":{"input_tokens":100,"cache_read_input_tokens":200,"cache_creation_input_tokens":50,"output_tokens":10},"content":[{"type":"text","text":"step"}]}}`,
		`{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":20,"cache_creation_input_tokens":0,"output_tokens":5},"content":[{"type":"text","text":"final"}]}}`,
		`{"type":"result","subtype":"success","usage":{"input_tokens":10,"output_tokens":5}}`,
	} {
		tr.feed(rec, rec, line, true)
	}
	u := tr.StreamUsage()
	if u == nil || u.ContextTokens != 30 {
		t.Fatalf("usage = %+v, want x_context_tokens last assistant 30 (not 380 summed)", u)
	}
	if !strings.Contains(rec.Body.String(), `"x_context_tokens":30`) {
		t.Fatalf("usage chunk missing x_context_tokens: %s", rec.Body.String())
	}
}

func TestStreamIgnoresSubagentAssistantContextTokens(t *testing.T) {
	rec := httptest.NewRecorder()
	tr := newSSETranslator("chatcmpl-ctx-sub", 1, "m", "", identityMeter{}, "")
	for _, line := range []string{
		`{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":20,"output_tokens":5},"content":[{"type":"text","text":"main"}]}}`,
		// A subagent's own request runs in a separate context and arrives
		// after the main answer; it must not replace x_context_tokens.
		`{"type":"assistant","parent_tool_use_id":"toolu_sub","message":{"usage":{"input_tokens":9000,"cache_read_input_tokens":8000,"output_tokens":5},"content":[{"type":"text","text":"subagent"}]}}`,
		`{"type":"result","subtype":"success","usage":{"input_tokens":10,"output_tokens":5}}`,
	} {
		tr.feed(rec, rec, line, true)
	}
	u := tr.StreamUsage()
	if u == nil || u.ContextTokens != 30 {
		t.Fatalf("usage = %+v, want main-chain x_context_tokens 30 (not subagent 17000)", u)
	}
}

func TestBufferedStreamReportsLastAssistantContextTokens(t *testing.T) {
	writeFakeClaude(t, `echo '{"type":"system","subtype":"init"}'
echo '{"type":"assistant","message":{"usage":{"input_tokens":100,"cache_read_input_tokens":200,"cache_creation_input_tokens":50,"output_tokens":10},"content":[{"type":"text","text":"step"}]}}'
echo '{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":20,"output_tokens":5},"content":[{"type":"text","text":"final"}]}}'
echo '{"type":"result","subtype":"success","result":"final","usage":{"input_tokens":10,"output_tokens":5}}'
`)
	sessionStore = sessions.New(t.TempDir())

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handleBufferedStreamResponse(w, r, []string{"--model", "m"}, "hi", "chat-ctx", 1, "m", true, "", nil, "")
	}))
	defer srv.Close()

	resp, err := http.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(body), `"x_context_tokens":30`) {
		t.Fatalf("buffered stream missing last-step x_context_tokens: %s", body)
	}
}

func TestNonStreamReportsLastAssistantContextTokens(t *testing.T) {
	writeFakeClaude(t, `/bin/cat >/dev/null
echo '{"type":"assistant","message":{"usage":{"input_tokens":100,"cache_read_input_tokens":200,"cache_creation_input_tokens":50,"output_tokens":10},"content":[{"type":"text","text":"step"}]}}'
echo '{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":20,"output_tokens":5},"content":[{"type":"text","text":"final"}]}}'
echo '{"type":"result","subtype":"success","result":"final","usage":{"input_tokens":10,"output_tokens":5}}'
`)
	sessionStore = sessions.New(t.TempDir())
	rec := httptest.NewRecorder()
	handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), []string{"--model", "m"}, "hi", "chat-ctx-ns", 1, "m", false, "", nil, "")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", rec.Code, rec.Body.String())
	}
	var resp openai.ChatCompletionResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("bad response: %v (%s)", err, rec.Body.String())
	}
	if resp.Usage == nil || resp.Usage.ContextTokens != 30 {
		t.Fatalf("usage = %+v, want x_context_tokens 30", resp.Usage)
	}
}

func TestClaudeAutoCompactPctAndEnvPreservation(t *testing.T) {
	for _, tc := range []struct {
		max  int
		want int
	}{
		{0, 0},
		{100000, 50},
		{40000, 20},
		{190000, 95},
		{200000, 0},
		{1000000, 0},
	} {
		if got := claudeAutoCompactPct(tc.max); got != tc.want {
			t.Fatalf("claudeAutoCompactPct(%d) = %d, want %d", tc.max, got, tc.want)
		}
	}

	// With no cap configured, an existing CLAUDE_AUTOCOMPACT_PCT_OVERRIDE in the
	// relay's own environment must pass through cleanEnv and claudeContextEnv
	// untouched.
	t.Setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "77")
	if got, ok := envValue(cleanEnv(nil), "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"); !ok || got != "77" {
		t.Fatalf("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE = %q ok=%v, want preserved 77", got, ok)
	}
	// No cap also preserves an override coming from request env_vars.
	env := cleanEnv(claudeContextEnv(map[string]string{"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "66", "OTHER": "1"}, 0))
	if got, ok := envValue(env, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"); !ok || got != "66" {
		t.Fatalf("request override = %q ok=%v, want preserved 66", got, ok)
	}
	if got, ok := envValue(env, "OTHER"); !ok || got != "1" {
		t.Fatalf("OTHER = %q ok=%v, want preserved 1", got, ok)
	}

	// A cap below 200K maps onto the 200K base and overrides the value.
	env = cleanEnv(claudeContextEnv(map[string]string{"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "77"}, 100000))
	if got, ok := envValue(env, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"); !ok || got != "50" {
		t.Fatalf("override = %q ok=%v, want 50", got, ok)
	}
	// A cap at/above 200K sets no override and leaves the inherited value alone.
	t.Setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "77")
	env = cleanEnv(claudeContextEnv(nil, 200000))
	if got, ok := envValue(env, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"); !ok || got != "77" {
		t.Fatalf("inherited override = %q ok=%v, want preserved 77", got, ok)
	}
}

func TestHandlerInjectsAutoCompactOverride(t *testing.T) {
	pctFile := filepath.Join(t.TempDir(), "pct.txt")
	writeFakeClaude(t, `cat >/dev/null
printf '%s' "${CLAUDE_AUTOCOMPACT_PCT_OVERRIDE-}" > "$PCTFILE"
echo '{"type":"result","subtype":"success","result":"answer","usage":{"input_tokens":10,"output_tokens":2}}'
`)
	sessionStore = sessions.New(t.TempDir())
	body := fmt.Sprintf(`{"model":"claude-opus-5-6","messages":[{"role":"user","content":"hi"}],"max_context_tokens":100000,"env_vars":{"PCTFILE":%q}}`, pctFile)
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d: %s", rec.Code, rec.Body.String())
	}
	data, err := os.ReadFile(pctFile)
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != "50" {
		t.Fatalf("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE = %q, want 50", data)
	}
}

// Zero-impact: a turn that does not configure max_context_tokens (omitted or
// 0) must hand the Claude CLI exactly the same environment and arguments as
// before the context-limit feature existed, including any
// CLAUDE_AUTOCOMPACT_PCT_OVERRIDE already present in the relay environment.
func TestUnsetMaxContextTokensLeavesClaudeEnvArgsUnchanged(t *testing.T) {
	writeFakeClaude(t, `cat >/dev/null
{
  printf 'ARGS'
  for a in "$@"; do printf ' <%s>' "$a"; done
  printf '\n'
  env | LC_ALL=C sort | grep -v '^DUMPFILE='
} > "$DUMPFILE"
echo '{"type":"result","subtype":"success","result":"ok","usage":{"input_tokens":10,"output_tokens":2}}'
`)
	t.Setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "77")
	t.Setenv("CLAUDE_ZERO_IMPACT_PROBE", "keep-me")
	sessionStore = sessions.New(t.TempDir())

	run := func(extra string) string {
		t.Helper()
		dumpFile := filepath.Join(t.TempDir(), "dump.txt")
		body := fmt.Sprintf(`{"model":"claude-opus-5-6","messages":[{"role":"user","content":"hi"}],"env_vars":{"DUMPFILE":%q}%s}`, dumpFile, extra)
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d: %s", rec.Code, rec.Body.String())
		}
		data, err := os.ReadFile(dumpFile)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}

	omitted := run("")
	zero := run(`,"max_context_tokens":0`)
	if omitted != zero {
		t.Fatalf("max_context_tokens=0 changed the CLI invocation:\nomitted:\n%s\nzero:\n%s", omitted, zero)
	}
	if !strings.Contains(omitted, "\nCLAUDE_AUTOCOMPACT_PCT_OVERRIDE=77\n") {
		t.Fatalf("inherited CLAUDE_AUTOCOMPACT_PCT_OVERRIDE was changed:\n%s", omitted)
	}
	if !strings.Contains(omitted, "\nCLAUDE_ZERO_IMPACT_PROBE=keep-me\n") {
		t.Fatalf("inherited environment changed:\n%s", omitted)
	}
	if !strings.Contains(omitted, "<--model> <claude-opus-5-6>") {
		t.Fatalf("CLI args missing expected model flag:\n%s", omitted)
	}
}
