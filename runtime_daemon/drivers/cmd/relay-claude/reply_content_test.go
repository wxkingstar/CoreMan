package main

import (
	"encoding/json"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// readReply is what the platform reads from one streamed answer.
type readReply struct {
	text, thinking string
	usage          *openai.UsageInfo
}

func (r *readReply) read(t *testing.T, stream string) {
	t.Helper()
	for _, line := range strings.Split(stream, "\n") {
		data, ok := strings.CutPrefix(line, "data: ")
		if !ok || data == "[DONE]" {
			continue
		}
		var chunk openai.ChatCompletionResponse
		if err := json.Unmarshal([]byte(data), &chunk); err != nil {
			t.Fatalf("chunk %q: %v", data, err)
		}
		if chunk.Usage != nil {
			r.usage = chunk.Usage
		}
		for _, choice := range chunk.Choices {
			if choice.Delta != nil {
				r.text += choice.Delta.ContentString()
				r.thinking += choice.Delta.Thinking
			}
		}
	}
}

// translateReply feeds claude's output lines of one turn to the translator.
func translateReply(t *testing.T, lines ...string) (got readReply) {
	t.Helper()
	tr := newSSETranslator("chat-reply", 1, "m", "", identityMeter{}, "")
	rec := httptest.NewRecorder()
	for _, line := range lines {
		tr.feed(rec, rec, line, true)
	}
	got.read(t, rec.Body.String())
	return got
}

// streamReply runs one streamed turn of a claude that prints lines.
func streamReply(t *testing.T, handler streamTurnHandler, lines ...string) (got readReply) {
	t.Helper()
	writeFakeClaude(t, `printf '%s\n' "$LINES"`)
	got.read(t, openFakeTurn(t, handler, map[string]string{"LINES": strings.Join(lines, "\n")}).rest(5*time.Second))
	return got
}

const (
	thinkingLine = `{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Compare both plans."}}}`
	streamedLine = `{"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Take plan B."}}}`
	completeLine = `{"type":"assistant","message":{"content":[{"type":"thinking","thinking":"Compare both plans."},{"type":"text","text":"Take plan B."}]}}`
	successLine  = `{"type":"result","subtype":"success","result":"Take plan B."}`
)

// The thinking shows in the process area while claude is still working on the
// answer; it is never part of the answer.
func TestThinkingIsForwardedApartFromTheAnswer(t *testing.T) {
	if got := translateReply(t, thinkingLine); got.thinking != "Compare both plans." || got.text != "" {
		t.Fatalf("before the answer: %+v", got)
	}
	if got := translateReply(t, thinkingLine, streamedLine, completeLine, successLine); got.thinking != "Compare both plans." || got.text != "Take plan B." {
		t.Fatalf("whole turn: %+v", got)
	}
}

// Messages the CLI writes itself come without a streamed copy: the complete
// message is then the answer. With a streamed copy it adds nothing.
func TestCompleteMessageIsTheAnswerOnlyWhenNothingWasStreamed(t *testing.T) {
	for name, lines := range map[string][]string{
		"complete only":          {completeLine, successLine},
		"streamed, then in full": {streamedLine, completeLine, successLine},
	} {
		for path, handler := range streamTurnHandlers {
			if got := streamReply(t, handler, lines...); got.text != "Take plan B." {
				t.Errorf("%s, %s: answer = %q", path, name, got.text)
			}
		}
	}
}

// The platform bills cache reads and cache writes at their own prices, so the
// usage has to keep them apart within the total input.
func TestUsageKeepsCacheReadsAndWritesApart(t *testing.T) {
	// Subagents may use another model: both count. The bare usage covers the
	// main agent only and is not used then.
	byModel := `{"type":"result","subtype":"success","usage":{"input_tokens":1,"output_tokens":1,"cache_read_input_tokens":1,"cache_creation_input_tokens":1},"modelUsage":{
		"main":{"inputTokens":100,"outputTokens":20,"cacheReadInputTokens":3000,"cacheCreationInputTokens":400},
		"child":{"inputTokens":7,"outputTokens":3,"cacheReadInputTokens":50,"cacheCreationInputTokens":6}}}`
	bare := `{"type":"result","subtype":"success","usage":{"input_tokens":5,"output_tokens":6,"cache_read_input_tokens":70,"cache_creation_input_tokens":8}}`
	for name, tc := range map[string]struct {
		result string
		want   openai.UsageInfo
	}{
		"by model": {byModel, openai.UsageInfo{PromptTokens: 3563, CompletionTokens: 23, TotalTokens: 3586, PromptTokensDetails: &openai.PromptTokensDetails{CachedTokens: 3050, CacheCreationTokens: 406}}},
		"bare":     {bare, openai.UsageInfo{PromptTokens: 83, CompletionTokens: 6, TotalTokens: 89, PromptTokensDetails: &openai.PromptTokensDetails{CachedTokens: 70, CacheCreationTokens: 8}}},
	} {
		for path, handler := range streamTurnHandlers {
			if got := streamReply(t, handler, strings.ReplaceAll(tc.result, "\n", "")); got.usage == nil || !reflect.DeepEqual(*got.usage, tc.want) {
				t.Errorf("%s, %s: usage = %+v", path, name, got.usage)
			}
		}
	}
}

// A reply that went on after a message was added has two results; its usage is
// that of both.
func TestUsageOfAContinuedReplyAddsUp(t *testing.T) {
	tr := newSSETranslator("chat-continued", 1, "m", "", identityMeter{}, "")
	rec := httptest.NewRecorder()
	result := `{"type":"result","subtype":"success","usage":{"input_tokens":5,"output_tokens":6,"cache_read_input_tokens":70,"cache_creation_input_tokens":8}}`
	tr.more = true
	tr.feed(rec, rec, result, true)
	tr.more = false
	tr.feed(rec, rec, result, true)
	var got readReply
	got.read(t, rec.Body.String())
	want := openai.UsageInfo{PromptTokens: 166, CompletionTokens: 12, TotalTokens: 178, PromptTokensDetails: &openai.PromptTokensDetails{CachedTokens: 140, CacheCreationTokens: 16}}
	if got.usage == nil || !reflect.DeepEqual(*got.usage, want) {
		t.Fatalf("usage = %+v", got.usage)
	}
}
