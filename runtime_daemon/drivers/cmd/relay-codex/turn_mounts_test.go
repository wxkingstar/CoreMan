package main

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

// pkg/openai/testdata/turn_mounts.json holds the variables of some turns as the
// platform sends them, and the servers they stand for; the platform's side of it
// is tests/api/test_turn_mount_names.py. A name the driver does not find means
// "not in this turn", so after a rename on one side the tools are just gone.
func TestTurnMountsWhatThePlatformSent(t *testing.T) {
	data, err := os.ReadFile("../../pkg/openai/testdata/turn_mounts.json")
	if err != nil {
		t.Fatal(err)
	}
	type server struct{ URL, Token string }
	var turns map[string]struct {
		Env     map[string]string
		Mounted map[string]server
	}
	if err := json.Unmarshal(data, &turns); err != nil || len(turns) == 0 {
		t.Fatalf("%d turns: %v", len(turns), err)
	}
	for name, turn := range turns {
		t.Run(name, func(t *testing.T) {
			mounted := map[string]server{}
			input := buildCodexInput(&openai.ChatCompletionRequest{EnvVars: turn.Env}, "m", "", "")
			for key, value := range input.App.Config {
				if config, ok := value.(map[string]any); ok && config["enabled"] == true {
					headers, _ := config["http_headers"].(map[string]string)
					url, _ := config["url"].(string)
					mounted[strings.TrimPrefix(key, "mcp_servers.")] = server{url, strings.TrimPrefix(headers["Authorization"], "Bearer ")}
				}
			}
			if !reflect.DeepEqual(mounted, turn.Mounted) {
				t.Errorf("mounted %v\nwant    %v", mounted, turn.Mounted)
			}
		})
	}
}
