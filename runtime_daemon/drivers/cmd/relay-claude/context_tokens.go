package main

import "strconv"

// claudeAutoCompactPct converts the platform's max_context_tokens into Claude
// Code's native auto-compact percentage. Claude Code's window is 200K on the
// standard models and 1M on the long-window ones; a percentage derived from the
// wrong base would either never fire or fire far too early. Without a reliable
// window size we only handle caps below 200K against the 200K base; larger caps
// are left to the platform's x_context_tokens hard backstop instead.
func claudeAutoCompactPct(maxContextTokens int) int {
	if maxContextTokens <= 0 || maxContextTokens >= 200000 {
		return 0
	}
	pct := maxContextTokens * 100 / 200000
	if pct < 20 {
		pct = 20
	}
	if pct > 95 {
		pct = 95
	}
	return pct
}

// claudeContextEnv returns a copy of env with CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
// set from max_context_tokens. When the turn sets no cap (<= 0), or the cap
// yields no usable percentage, env is returned unchanged so an existing
// CLAUDE_AUTOCOMPACT_PCT_OVERRIDE is preserved verbatim.
func claudeContextEnv(env map[string]string, maxContextTokens int) map[string]string {
	pct := claudeAutoCompactPct(maxContextTokens)
	if pct <= 0 {
		return env
	}
	out := make(map[string]string, len(env)+1)
	for k, v := range env {
		if k == "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" {
			continue
		}
		out[k] = v
	}
	out["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = strconv.Itoa(pct)
	return out
}
