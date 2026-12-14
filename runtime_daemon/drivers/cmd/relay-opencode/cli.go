package main

import (
	"context"
	"os/exec"
	"regexp"
	"strconv"
	"sync"
	"time"
)

// opencode 2.x keeps the `opencode` command but changes what the driver relies
// on (verified on 2.4.0 against 1.19.5):
//
//   - `--log-level` takes lowercase names; 1.x only takes uppercase ones.
//   - A run starts a private server with `--standalone`; without it the CLI
//     attaches to the user's background service.
//   - A failed model call is an `error` event and the run exits 1, so nothing
//     needs to be read from the logs.
//   - `--session <unknown>` creates a session with that ID instead of failing.
//   - The reasoning effort is part of the model, `provider/model#variant`, and
//     a variant the model does not have fails the run.
//   - Credentials live in opencode.db, so a seat's key is imported there and
//     made the active one (seatcred.go) instead of pointing XDG_DATA_HOME at
//     the seat.
//
// The node may still run 1.x until its CLI is upgraded, so both are supported.

// generationTTL is how long a detected CLI generation is trusted; an upgrade
// of the CLI under a running driver is picked up after this.
const generationTTL = 5 * time.Minute

var cliVersion = regexp.MustCompile(`(\d+)\.\d+`)

// detectGeneration runs `opencode --version`; tests replace it.
var detectGeneration = func() int {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "opencode", "--version").Output()
	if err != nil {
		return 0
	}
	m := cliVersion.FindSubmatch(out)
	if m == nil {
		return 0
	}
	major, _ := strconv.Atoi(string(m[1]))
	return major
}

var generation struct {
	sync.Mutex
	value int
	at    time.Time
}

// cliGeneration is the major version of the installed CLI: 1 or 2 (2 also
// stands for anything newer). A failed check keeps the last known value, or
// counts as 2, the version the driver is written for; a missing CLI then fails
// the run on its own.
func cliGeneration() int {
	generation.Lock()
	defer generation.Unlock()
	if generation.value != 0 && time.Since(generation.at) < generationTTL {
		return generation.value
	}
	switch detectGeneration() {
	case 0:
		if generation.value != 0 {
			return generation.value
		}
		return 2
	case 1:
		generation.value = 1
	default:
		generation.value = 2
	}
	generation.at = time.Now()
	return generation.value
}

func v2() bool { return cliGeneration() >= 2 }
