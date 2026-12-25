package main

import (
	"context"
	"os/exec"
	"regexp"
	"slices"
	"strconv"
	"sync"
	"time"
)

// The CLI records the system prompt of a conversation's first request and, on
// every later --resume, sends that record instead of the one it was launched
// with, until the conversation is compacted (verified on 2.1.353). Sessions
// here stay open for days, so rules the platform has changed since would never
// reach them. `--system-prompt-snapshot off` sends the prompt of this launch
// on every request; it has to be passed each time, one launch without it goes
// back to the first record. Changed memory files, CLAUDE.md, MCP servers,
// branches or dates do not rewrite the cached history either way; only a
// changed system prompt does.

// promptSnapshotSince is the first CLI version that takes the flag; an older
// one refuses to start with it.
var promptSnapshotSince = []int{2, 1, 267}

// versionTTL is how long a detected CLI version is trusted; an upgrade of the
// CLI under a running driver is picked up after this.
const versionTTL = 5 * time.Minute

var versionPattern = regexp.MustCompile(`(\d+)\.(\d+)\.(\d+)`)

// detectVersion runs `claude --version`; nil means the check failed. Tests
// replace it.
var detectVersion = func() []int {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "claude", "--version").Output()
	if err != nil {
		return nil
	}
	return parseVersion(string(out))
}

func parseVersion(output string) []int {
	m := versionPattern.FindStringSubmatch(output)
	if m == nil {
		return nil
	}
	version := make([]int, 3)
	for i := range version {
		version[i], _ = strconv.Atoi(m[i+1])
	}
	return version
}

var installed struct {
	sync.Mutex
	version []int
	at      time.Time
}

// takesPromptSnapshot reports whether the installed CLI knows the flag. A
// failed check keeps the last known version; with none known the flag is left
// out, which only costs the session its newer rules.
func takesPromptSnapshot() bool {
	installed.Lock()
	defer installed.Unlock()
	if installed.version == nil || time.Since(installed.at) >= versionTTL {
		if version := detectVersion(); version != nil {
			installed.version, installed.at = version, time.Now()
		}
	}
	return slices.Compare(installed.version, promptSnapshotSince) >= 0
}
