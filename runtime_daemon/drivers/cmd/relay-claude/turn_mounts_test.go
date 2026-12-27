package main

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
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
			args, _ := buildClaudeArgs(&openai.ChatCompletionRequest{EnvVars: turn.Env}, "m", textPrompt("hi"), "")
			var config struct {
				MCPServers map[string]struct {
					URL     string
					Headers map[string]string
				}
			}
			if i := slices.Index(args, "--mcp-config"); i < 0 || json.Unmarshal([]byte(args[i+1]), &config) != nil {
				t.Fatalf("no servers in %q", args)
			}
			// The CLI fills the token in from its environment.
			env := map[string]string{}
			for _, entry := range cleanEnv(turn.Env) {
				key, value, _ := strings.Cut(entry, "=")
				env[key] = value
			}
			for name, s := range config.MCPServers {
				authorization := os.Expand(s.Headers["Authorization"], func(key string) string { return env[key] })
				mounted[name] = server{s.URL, strings.TrimPrefix(authorization, "Bearer ")}
			}
			if !reflect.DeepEqual(mounted, turn.Mounted) {
				t.Errorf("mounted %v\nwant    %v", mounted, turn.Mounted)
			}
		})
	}
}
