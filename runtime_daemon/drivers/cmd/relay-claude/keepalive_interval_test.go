package main

import (
	"testing"
	"time"
)

// The daemon and the platform give up on a stream that said nothing for 120s,
// which stops the turn. Keepalives leave room for a late or lost one.
func TestKeepalivesComeWellBeforeTheReadTimeout(t *testing.T) {
	const readTimeout = 120 * time.Second
	for name, interval := range map[string]time.Duration{
		"chat stream": heartbeatInterval, "live stream": liveKeepalive,
	} {
		if interval <= 0 || 2*interval >= readTimeout {
			t.Errorf("%s: a keepalive every %s, readers give up after %s", name, interval, readTimeout)
		}
	}
}
