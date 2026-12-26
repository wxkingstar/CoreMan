package openai

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestSystemMCPsValidatesEachMount(t *testing.T) {
	env := map[string]string{
		"COREMAN_SYSTEM_MCPS": `[{"key":"lookup","url":"https://mcp.example.test/mcp"},` +
			`{"key":"failed","url":""},` +
			`{"key":"plain","url":"http://mcp.example.test/mcp"},` +
			`{"key":"notoken","url":"https://mcp.example.test/mcp"},` +
			`{"key":"Bad-Key","url":"https://mcp.example.test/mcp"},` +
			`{"key":"lookup","url":"https://other.example.test/mcp"}]`,
		"BOT_TOKEN_LOOKUP": "token-lookup",
		"BOT_TOKEN_PLAIN":  "token-plain",
	}
	want := []SystemMCP{
		{Key: "lookup", URL: "https://mcp.example.test/mcp"},
		{Key: "failed"},
		{Key: "plain"},
		{Key: "notoken"},
	}
	if got := SystemMCPs(env); !reflect.DeepEqual(got, want) {
		t.Fatalf("got %+v, want %+v", got, want)
	}
	if SystemMCPs(map[string]string{"COREMAN_SYSTEM_MCPS": "not json"}) != nil {
		t.Fatal("invalid JSON must mount nothing")
	}
	if SystemMCPs(nil) != nil {
		t.Fatal("no mounts expected")
	}
}

// The sample is what CoreMan's own mounts look like; tests/unit/test_platform_mcp_mounts.py
// asserts that the platform produces exactly these entries.
func TestPlatformMountsAreAccepted(t *testing.T) {
	raw, err := os.ReadFile("../../../../tests/fixtures/platform_mcp_mounts.json")
	if err != nil {
		t.Fatal(err)
	}
	var samples []map[string]any
	if err := json.Unmarshal(raw, &samples); err != nil || len(samples) == 0 {
		t.Fatalf("samples=%v err=%v", samples, err)
	}
	for _, sample := range samples {
		mount, _ := json.Marshal([]map[string]any{{"key": "own", "url": sample["url"], "platform": sample["platform"]}})
		env := map[string]string{"COREMAN_SYSTEM_MCPS": string(mount), "BOT_TOKEN_OWN": "token"}
		if got := SystemMCPs(env); len(got) != 1 || got[0].URL != sample["url"] {
			t.Errorf("%v: got %+v", sample, got)
		}
		delete(env, "BOT_TOKEN_OWN")
		if got := SystemMCPs(env); len(got) != 1 || got[0].URL != "" {
			t.Errorf("%v without a token: got %+v", sample, got)
		}
	}
}

func TestSystemMCPTokensAreRedacted(t *testing.T) {
	env := map[string]string{"BOT_TOKEN_LOOKUP": "secret-value"}
	if got := RedactCollaborationToken("auth secret-value failed", env); got != "auth [REDACTED] failed" {
		t.Fatalf("token not redacted: %s", got)
	}
}
