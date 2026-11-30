package main

import "strings"

// withResumeFallback puts the platform's text continuation into the turn block
// of a fresh-session prompt, right before the latest closing [/SYS_TURN:...]
// line, so the model reads it as platform text. It is used when a conversation
// the platform expected to be here (carried over from another runtime) is not:
// there is no binding for the session, or the resume does not find it and the
// turn is re-run in a new conversation. Either would otherwise start with no
// context. User text cannot carry the marker
// (the platform strips it). Without a block, note goes first.
func withResumeFallback(prompt, note string) string {
	if note == "" {
		return prompt
	}
	if i := strings.LastIndex(prompt, "\n[/SYS_TURN:"); i >= 0 {
		return prompt[:i] + "\n" + note + prompt[i:]
	}
	return note + "\n\n" + prompt
}
