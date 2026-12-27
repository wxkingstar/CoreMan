package openai

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// testdata/stream_events.json holds one chunk of each kind the drivers stream;
// tests/unit/test_driver_stream_events.py reads the same file with the
// platform's parser. The platform takes a field it does not find as not sent:
// after a rename here cached tokens would be billed as plain input, and images
// would be dropped, without an error anywhere.
func TestStreamEventsMatchThePlatformSample(t *testing.T) {
	stop := "stop"
	delta := func(message ChatMessage) []ChatCompletionChoice {
		message.Role = "assistant"
		return []ChatCompletionChoice{{Delta: &message}}
	}
	events := map[string]ChatCompletionResponse{
		"text":     {Choices: []ChatCompletionChoice{{Delta: NewChatMessage("assistant", "The plan is ready.")}}},
		"thinking": {Choices: delta(ChatMessage{Thinking: "Check the plan first."})},
		"tool": {Choices: delta(ChatMessage{ToolCalls: []ToolCall{{
			ID: "call_1", Type: "function", Function: ToolCallFunction{Name: "Read", Arguments: "{}"},
			Summary: "Read the release plan", Target: "docs/plan.md",
		}}})},
		"image": {Choices: delta(ChatMessage{Images: []*Image{{
			Name: "chart.png", MimeType: "image/png", Alt: "Orders per day", Data: "iVBORw0KGgo=",
		}}})},
		"plan":   {Choices: delta(ChatMessage{Plan: []PlanItem{{Text: "Read the plan", Status: "completed"}, {Text: "Draw the chart", Status: "in_progress"}}})},
		"finish": {XActualModel: "claude-opus-5-6", Choices: []ChatCompletionChoice{{Delta: NewChatMessage("", ""), FinishReason: &stop}}},
		"usage": {
			Choices: []ChatCompletionChoice{}, Usage: BuildUsageInfo(300, 25, 1200, 40),
			XRateLimits: map[string]any{"five_hour": map[string]any{"used_percentage": 42}},
		},
		"error": {XRelayError: true, Choices: []ChatCompletionChoice{{Delta: NewChatMessage("assistant", "incomplete_result: the CLI exited early")}}},
	}

	data, err := os.ReadFile("testdata/stream_events.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples map[string]any
	if err := json.Unmarshal(data, &samples); err != nil {
		t.Fatal(err)
	}
	if len(samples) != len(events) {
		t.Errorf("%d samples for %d events", len(samples), len(events))
	}
	for name, event := range events {
		event.ID, event.Object, event.Created, event.Model = "chatcmpl-1", "chat.completion.chunk", 1700000000, "demo-model"
		raw, err := json.Marshal(event)
		if err != nil {
			t.Fatal(err)
		}
		var sent any
		if err := json.Unmarshal(raw, &sent); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(sent, samples[name]) {
			t.Errorf("%s: the driver sends %s\nthe sample has %v", name, raw, samples[name])
		}
	}
}
