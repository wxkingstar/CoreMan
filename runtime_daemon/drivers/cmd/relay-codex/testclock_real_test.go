//go:build !go1.25

package main

import "testing"

// One keepalive takes 30 seconds; testing/synctest came with Go 1.25.
const keepalivesToSee = 1

// onTestClock runs f on the real clock.
func onTestClock(t *testing.T, f func(t *testing.T)) { f(t) }
