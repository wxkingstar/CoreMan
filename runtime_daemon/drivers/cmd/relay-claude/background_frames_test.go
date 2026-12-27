package main

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

// testdata/background_frames.json holds the frames a session with background
// tasks sends the platform; tests/unit/test_driver_stream_events.py reads the
// same file with the platform's parser. The platform takes a field it does not
// find as unknown, so a renamed time only shows as a card that no longer says
// how long a task has been silent.
func TestBackgroundFramesMatchThePlatformSample(t *testing.T) {
	const deadline = 4102444800
	began := time.Now().Add(-2 * time.Second).Unix()
	e := newLiveEnv(t)
	chat := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-frames", "u1", "spawn work", deadline, nil)).rest(10 * time.Second)
	attach := e.stream(context.Background(), "/live/attach", []byte(`{"session_id":"sess-frames"}`))
	table := attach.until(`"background_tasks"`, 5*time.Second)
	joined := e.stream(context.Background(), "/v1/chat/completions", chatBody("sess-frames", "u1", "how far", deadline, nil)).rest(5 * time.Second)
	merged := attach.until(`"turn_end"`, 5*time.Second)
	e.touch("complete_t1")
	attach.until(`"turn_end"`, 5*time.Second)
	e.touch("complete_t2")
	ended := attach.rest(10 * time.Second)

	// Task times are the only values that differ from run to run.
	var settle func(value any) any
	settle = func(value any) any {
		switch value := value.(type) {
		case map[string]any:
			for key, item := range value {
				value[key] = settle(item)
			}
		case []any:
			for i, item := range value {
				value[i] = settle(item)
			}
		case float64:
			if int64(value) >= began && int64(value) <= time.Now().Unix()+1 {
				return float64(1700000000)
			}
		}
		return value
	}
	frames := map[string]any{}
	for key, stream := range map[string]string{"background": chat, "background_tasks": table, "live_joined": joined, "turn_end": merged, "background_end": ended} {
		for _, line := range strings.Split(stream, "\n") {
			if !strings.Contains(line, `"x_runtime":{"`+key+`":`) {
				continue
			}
			var frame any
			if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &frame); err != nil {
				t.Fatalf("%s: %v", line, err)
			}
			frames[key] = settle(frame)
		}
	}

	data, err := os.ReadFile("testdata/background_frames.json")
	if err != nil {
		t.Fatal(err)
	}
	var want map[string]any
	if err := json.Unmarshal(data, &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(frames, want) {
		got, _ := json.MarshalIndent(frames, "", "  ")
		t.Errorf("the frames differ from testdata/background_frames.json:\n%s", got)
	}
}
