package main

import (
	"encoding/json"
	"errors"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

const (
	// threadInRequest reads the thread a request is about.
	threadInRequest = `thread=${line#*'"threadId":"'}; thread=${thread%%'"'*}
`
	// resumeOwnThread resumes any thread but dead-thread, whose rollout is gone.
	resumeOwnThread = threadInRequest + `if [ "$thread" = dead-thread ]; then ` + staleResume + `; else say "{\"id\":$id,\"result\":{\"thread\":{\"id\":\"$thread\"}}}"; fi`
	// reportTotals sends $TOTAL as the thread's totals, as codex does before a turn ends.
	reportTotals = threadInRequest + turnBegun + `say "{\"method\":\"thread/tokenUsage/updated\",\"params\":{\"threadId\":\"$thread\",\"tokenUsage\":{\"total\":$TOTAL}}}"
`
	answerInThread = `say "{\"method\":\"item/completed\",\"params\":{\"threadId\":\"$thread\",\"item\":{\"type\":\"agentMessage\",\"id\":\"a\",\"text\":\"done\"}}}"
say "{\"method\":\"turn/completed\",\"params\":{\"threadId\":\"$thread\",\"turn\":{\"id\":\"u1\",\"status\":\"completed\"}}}"`
)

// withAccounting is the state main sets up: bindings and usage baselines next
// to each other in the sessions directory.
func withAccounting(t *testing.T) {
	t.Helper()
	withSessionState(t)
	t.Setenv("CODEX_HOME", t.TempDir())
	threads = newThreadMap(sessionStore.AbsDir())
	old := meter
	meter = newUsageMeter(sessionStore.AbsDir())
	t.Cleanup(func() { meter = old })
}

func setTotals(t *testing.T, input, cached, output int) {
	t.Helper()
	raw, _ := json.Marshal(map[string]int{"inputTokens": input, "cachedInputTokens": cached, "outputTokens": output})
	t.Setenv("TOTAL", string(raw))
}

// turnReport is what a turn tells the platform about itself.
type turnReport struct {
	text, finish, model, limits string
	usage                       *openai.UsageInfo
}

// reportedTurn sends one chat request through the endpoint.
func reportedTurn(t *testing.T, dir string, body map[string]any) turnReport {
	t.Helper()
	body["working_dir"] = dir
	body["stream_options"] = map[string]bool{"include_usage": true}
	if body["messages"] == nil {
		body["messages"] = []map[string]string{{"role": "user", "content": "hi"}}
	}
	raw, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(string(raw))))
	frames := []string{rec.Body.String()}
	if body["stream"] == true {
		frames = strings.Split(rec.Body.String(), "\n")
	}
	var r turnReport
	for _, line := range frames {
		line = strings.TrimPrefix(line, "data: ")
		if !strings.HasPrefix(line, "{") {
			continue
		}
		var c openai.ChatCompletionResponse
		if err := json.Unmarshal([]byte(line), &c); err != nil {
			t.Fatal(err)
		}
		if c.Usage != nil {
			r.usage = c.Usage
		}
		if c.XRateLimits != nil {
			limits, _ := json.Marshal(c.XRateLimits)
			r.limits = string(limits)
		}
		for _, choice := range c.Choices {
			for _, m := range []*openai.ChatMessage{choice.Delta, choice.Message} {
				if m != nil {
					r.text += m.ContentString()
				}
			}
			if choice.FinishReason != nil {
				r.finish, r.model = *choice.FinishReason, c.XActualModel
			}
		}
	}
	return r
}

func wantUsage(t *testing.T, r turnReport, prompt, cached, output int) {
	t.Helper()
	if r.finish != "stop" || r.usage == nil {
		t.Fatalf("turn: %+v", r)
	}
	got := 0
	if r.usage.PromptTokensDetails != nil {
		got = r.usage.PromptTokensDetails.CachedTokens
	}
	if r.usage.PromptTokens != prompt || got != cached || r.usage.CompletionTokens != output {
		t.Fatalf("usage = %d/%d/%d, want %d/%d/%d", r.usage.PromptTokens, got, r.usage.CompletionTokens, prompt, cached, output)
	}
}

// codex reports a thread's running totals; the platform bills what it is told.
func TestEachTurnReportsOnlyItsOwnUsage(t *testing.T) {
	withAccounting(t)
	dir := fakeCodex(t, appServerStub(resumeOwnThread, reportTotals+answerInThread))
	setTotals(t, 100, 40, 10)
	wantUsage(t, reportedTurn(t, dir, map[string]any{"session_id": "s", "stream": true}), 100, 40, 10)
	setTotals(t, 250, 90, 25)
	wantUsage(t, reportedTurn(t, dir, map[string]any{"session_id": "s", "stream": true}), 150, 50, 15)
	setTotals(t, 450, 90, 32)
	wantUsage(t, reportedTurn(t, dir, map[string]any{"session_id": "s"}), 200, 0, 7)
}

// The replacement of a lost thread counts from zero again.
func TestRebuiltThreadCountsFromZero(t *testing.T) {
	withAccounting(t)
	dir := fakeCodex(t, appServerStub(resumeOwnThread, reportTotals+answerInThread))
	if err := threads.Set("s", "dead-thread"); err != nil {
		t.Fatal(err)
	}
	meter.perTurn("s", codexUsage{InputTokens: 1000, CachedInputTokens: 400, OutputTokens: 100})
	setTotals(t, 90, 20, 9)
	r := reportedTurn(t, dir, map[string]any{"session_id": "s", "stream": true})
	wantUsage(t, r, 90, 20, 9)
	if threads.Get("s") != "fresh-thread" || !strings.Contains(r.text, strings.TrimSpace(staleThreadNotice)) {
		t.Fatalf("not rebuilt: %+v", r)
	}
}

// A forked thread starts with the totals of its source, however it was forked.
func TestForkedThreadCountsFromItsSource(t *testing.T) {
	for name, forkErr := range map[string]error{"app-server": nil, "exec": errors.New("unknown method thread/fork")} {
		t.Run(name, func(t *testing.T) {
			withAccounting(t)
			stubFork(t, "forked-thread", forkErr)
			dir := fakeCodex(t, `if [ "$1 $2 $3" = "exec fork main-thread" ]; then
  echo '{"type":"thread.started","thread_id":"exec-fork"}'
  echo '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}'
  echo '{"type":"turn.completed","usage":{"input_tokens":800,"cached_input_tokens":300,"output_tokens":70}}'
  exit 0
fi
`+appServerStub(resumeOwnThread, reportTotals+answerInThread))
			if err := threads.Set("main", "main-thread"); err != nil {
				t.Fatal(err)
			}
			meter.perTurn("main", codexUsage{InputTokens: 500, CachedInputTokens: 100, OutputTokens: 50})
			setTotals(t, 800, 300, 70)
			wantUsage(t, reportedTurn(t, dir, map[string]any{"session_id": "topic", "fork_session_id": "main", "stream": true}), 300, 200, 20)
			want := "forked-thread"
			if forkErr != nil {
				want = "exec-fork"
			}
			if got := threads.Get("topic"); got != want {
				t.Fatalf("topic runs on %q", got)
			}
		})
	}
}

// What codex recorded about the turn reaches the platform with the answer. The
// fake writes the record while it works; the far-off date stands for "just now".
func TestTurnReportsItsModelAndQuota(t *testing.T) {
	const (
		earlier = `{"timestamp":"2020-01-01T00:00:00Z","type":"turn_context","payload":{"model":"earlier-model"}}
{"timestamp":"2020-01-01T00:00:01Z","type":"event_msg","payload":{"type":"token_count","rate_limits":{"limit_id":"codex","primary":{"used_percent":7,"window_minutes":300}}}}
`
		record = `say '{"timestamp":"2099-01-01T00:00:00Z","type":"turn_context","payload":{"model":"actual-model"}}' >> "$ROLLOUT"
say '{"timestamp":"2099-01-01T00:00:01Z","type":"event_msg","payload":{"type":"token_count","rate_limits":{"limit_id":"codex","primary":{"used_percent":42,"window_minutes":300,"resets_at":5}}}}' >> "$ROLLOUT"
`
		limits = `{"five_hour":{"resets_at":5,"used_percentage":42},"observed_at":"2099-01-01T00:00:01Z"}`
		failed = `say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"usage limit reached"}}}}'`
	)
	cases := map[string]struct {
		turn                  string
		stream                bool
		finish, model, limits string
	}{
		"streamed":     {reportTotals + record + answerInThread, true, "stop", "actual-model", limits},
		"not streamed": {reportTotals + record + answerInThread, false, "stop", "actual-model", ""},
		// The quota matters most when it stopped the turn; the model proves nothing then.
		"failed": {reportTotals + record + failed, true, "error", "", limits},
		// Figures of an earlier turn are not passed off as this one's.
		"nothing recorded": {reportTotals + answerInThread, true, "stop", "", ""},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			withAccounting(t)
			day := filepath.Join(codexHome(), "sessions", "2020", "01", "01")
			if err := os.MkdirAll(day, 0700); err != nil {
				t.Fatal(err)
			}
			rollout := filepath.Join(day, "rollout-x-fresh-thread.jsonl")
			if err := os.WriteFile(rollout, []byte(earlier), 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("ROLLOUT", rollout)
			setTotals(t, 100, 40, 10)
			r := reportedTurn(t, fakeCodex(t, appServerStub("", c.turn)), map[string]any{"session_id": "s", "stream": c.stream})
			if r.finish != c.finish || r.model != c.model || r.limits != c.limits || r.usage == nil {
				t.Fatalf("%+v", r)
			}
		})
	}
}
