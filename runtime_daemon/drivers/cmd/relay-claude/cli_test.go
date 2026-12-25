package main

import (
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// Tests run without a known CLI version unless they ask for one: the fake
// CLIs do not answer --version.
func TestMain(m *testing.M) {
	detectVersion = func() []int { return nil }
	os.Exit(m.Run())
}

func useVersion(t *testing.T, version []int) {
	t.Helper()
	old := detectVersion
	reset := func() {
		installed.Lock()
		installed.version, installed.at = nil, time.Time{}
		installed.Unlock()
	}
	detectVersion = func() []int { return version }
	reset()
	t.Cleanup(func() { detectVersion = old; reset() })
}

func snapshotOff(req *openai.ChatCompletionRequest, systemPrompt string) bool {
	args, _ := buildClaudeArgs(req, "m", textPrompt("hi"), systemPrompt)
	return strings.Contains(strings.Join(args, " "), "--system-prompt-snapshot off")
}

func TestResumedSessionsGetTheCurrentSystemPrompt(t *testing.T) {
	resumed := &openai.ChatCompletionRequest{SessionID: "old"}
	for _, tc := range []struct {
		version []int
		want    bool
	}{
		{[]int{2, 1, 266}, false}, // does not know the flag and would not start
		{[]int{2, 1, 267}, true},
		{[]int{2, 2, 0}, true},
		{[]int{3, 0, 0}, true},
		{nil, false},
	} {
		useVersion(t, tc.version)
		if got := snapshotOff(resumed, "rules"); got != tc.want {
			t.Errorf("version %v: snapshot off = %v", tc.version, got)
		}
	}

	useVersion(t, []int{2, 1, 353})
	if !snapshotOff(&openai.ChatCompletionRequest{SystemPromptFile: "/shared/prompt"}, "") {
		t.Error("a prompt file is a system prompt too")
	}
	if snapshotOff(resumed, "") {
		t.Error("no system prompt was sent, nothing to keep current")
	}
}

func TestInstalledVersionIsRechecked(t *testing.T) {
	expire := func() {
		installed.Lock()
		installed.at = time.Now().Add(-2 * versionTTL)
		installed.Unlock()
	}
	useVersion(t, []int{2, 1, 100})
	if takesPromptSnapshot() {
		t.Fatal("old CLI reported as taking the flag")
	}
	// Upgraded under a running driver.
	detectVersion = func() []int { return []int{2, 1, 353} }
	if takesPromptSnapshot() {
		t.Fatal("version rechecked on every turn")
	}
	expire()
	if !takesPromptSnapshot() {
		t.Fatal("upgrade not picked up")
	}
	// A failed check keeps what was known.
	detectVersion = func() []int { return nil }
	expire()
	if !takesPromptSnapshot() {
		t.Fatal("a failed check dropped the known version")
	}
}

func TestVersionOutput(t *testing.T) {
	if got := parseVersion("2.1.353 (Claude Code)\n"); !slices.Equal(got, []int{2, 1, 353}) {
		t.Fatal(got)
	}
	if got := parseVersion("command not found"); got != nil {
		t.Fatal(got)
	}
}
