package main

import (
	"encoding/json"
	"strings"

	"clawrelay-api/pkg/openai"
)

// toolCommandBytes caps the command forwarded with a tool start; the platform
// only matches it against known long waits (gh run watch, sleep N, ...).
const toolCommandBytes = 1000

// toolTargetBytes caps the target forwarded with a tool start. The platform
// redacts it and keeps a short prefix.
const toolTargetBytes = 500

// toolTargetKeys are the input fields that name what a tool acts on, in order
// of preference.
var toolTargetKeys = []string{"file_path", "notebook_path", "pattern", "query", "url", "path"}

// toolCallTarget names what a tool call acts on: the file it reads or edits,
// the pattern it searches for, the URL it fetches. Bash has none: its command
// already travels in the arguments. Empty when the input names nothing known.
func toolCallTarget(name string, input []byte) string {
	if name == "Bash" || len(input) == 0 {
		return ""
	}
	var args map[string]json.RawMessage
	if json.Unmarshal(input, &args) != nil {
		return ""
	}
	for _, key := range toolTargetKeys {
		var value string
		if json.Unmarshal(args[key], &value) != nil {
			continue
		}
		value, _, _ = strings.Cut(strings.TrimSpace(value), "\n")
		if value == "" {
			continue
		}
		if len(value) > toolTargetBytes {
			value = strings.ToValidUTF8(value[:toolTargetBytes], "")
		}
		return value
	}
	return ""
}

// toolCallDetail derives what a tool start tells the platform about the call:
// a short human summary (Bash's own description) and a minimal argument object
// carrying the command. Other tools carry neither and show only their name.
func toolCallDetail(name string, input []byte) (summary, arguments string) {
	if name != "Bash" || len(input) == 0 {
		return "", ""
	}
	var args struct {
		Command     string `json:"command"`
		Description string `json:"description"`
	}
	if json.Unmarshal(input, &args) != nil {
		return "", ""
	}
	summary = openai.ShortSummary(args.Description)
	command := strings.TrimSpace(args.Command)
	if command == "" {
		return summary, ""
	}
	if len(command) > toolCommandBytes {
		command = strings.ToValidUTF8(command[:toolCommandBytes], "")
	}
	encoded, _ := json.Marshal(map[string]string{"command": command})
	return summary, string(encoded)
}
