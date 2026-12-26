//go:build go1.25

package main

import (
	"testing"
	"testing/synctest"
)

const keepalivesToSee = 3

// onTestClock runs f on a clock that jumps ahead whenever everything waits.
func onTestClock(t *testing.T, f func(t *testing.T)) { synctest.Test(t, f) }
