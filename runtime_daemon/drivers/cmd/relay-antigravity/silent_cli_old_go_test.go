//go:build !go1.25

package main

import (
	"flag"
	"testing"
)

// The tests of silent_cli_test.go need testing/synctest. Asked for by name on an
// older Go they would match nothing and still pass, so there they fail; a run of
// the whole package has TestSilentAntigravityKeepsTheStreamOpen and
// TestStuckCLIIsKilledAfterStopAndFreesTheSession, which wait for real.
func needsNewerGo(t *testing.T) {
	const reason = "needs testing/synctest: set GOTOOLCHAIN to Go 1.25 or later"
	if flag.Lookup("test.run").Value.String() != "" {
		t.Fatal(reason)
	}
	t.Skip(reason)
}

func TestStreamStaysAliveWhileAntigravityIsSilent(t *testing.T) { needsNewerGo(t) }

func TestStoppedAntigravityThatDoesNotEndIsKilledInTime(t *testing.T) { needsNewerGo(t) }
