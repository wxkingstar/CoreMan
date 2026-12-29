package main

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"clawrelay-api/pkg/openai"
)

// maxToolDetailBytes bounds what one tool item adds to the stream. A file_change
// item carries the whole file: a run of them on large files outpaces the reverse
// channel's buffer and fails the turn, while the worker only needs the tool name.
const maxToolDetailBytes = 16 * 1024

func capToolArguments(arguments string) string {
	if len(arguments) <= maxToolDetailBytes {
		return arguments
	}
	return fmt.Sprintf(`{"truncated":true,"bytes":%d}`, len(arguments))
}

func capToolDetail(text string) string {
	if len(text) <= maxToolDetailBytes {
		return text
	}
	kept := strings.ToValidUTF8(text[:maxToolDetailBytes], "")
	return fmt.Sprintf("%s\n…（内容过长已截断，共 %d 字节）\n", kept, len(text))
}

// codexEvent is one parsed line of `codex exec --json`. Codex's event schema
// is item-oriented: every assistant message, command execution, file edit,
// and reasoning step arrives as an `item.started` / `item.completed` pair.
type codexEvent struct {
	Type     string          `json:"type"`
	ThreadID string          `json:"thread_id,omitempty"`
	Item     *codexItem      `json:"item,omitempty"`
	Usage    *codexUsage     `json:"usage,omitempty"`
	Message  string          `json:"message,omitempty"`
	Error    json.RawMessage `json:"error,omitempty"`
	// ErrorInfo is the category of a turn.failed, see appTurnError.info.
	ErrorInfo string `json:"error_info,omitempty"`
}

// codexItem covers every concrete `item` payload codex emits. Different item
// types populate different fields; absent fields default to zero values.
type codexItem struct {
	ID                string          `json:"id"`
	Type              string          `json:"type"` // agent_message, command_execution, reasoning, file_change, ...
	Text              string          `json:"text,omitempty"`
	Command           string          `json:"command,omitempty"`
	AggregatedOutput  string          `json:"aggregated_output,omitempty"`
	ExitCode          *int            `json:"exit_code,omitempty"`
	Status            string          `json:"status,omitempty"`
	Server            string          `json:"server,omitempty"`
	Tool              string          `json:"tool,omitempty"`
	Arguments         json.RawMessage `json:"arguments,omitempty"`
	Query             string          `json:"query,omitempty"`
	Changes           json.RawMessage `json:"changes,omitempty"`
	Items             json.RawMessage `json:"items,omitempty"`
	Prompt            string          `json:"prompt,omitempty"`
	ReceiverThreadIDs []string        `json:"receiver_thread_ids,omitempty"`

	// Reasoning items carry their thought trace in `text` plus, in some CLI
	// versions, a `summary` / `parts` field. We capture raw to be lenient.
	Raw json.RawMessage `json:"-"`
}

// codexUsage is what `turn.completed.usage` reports. input_tokens here is the
// *total* prompt size (including cached); cached_input_tokens is the cached
// subset. We map cached_input_tokens → cache_read for the OpenAI shape.
type codexUsage struct {
	InputTokens       int `json:"input_tokens"`
	CachedInputTokens int `json:"cached_input_tokens"`
	OutputTokens      int `json:"output_tokens"`
}

// nativeToolCall maps every executable item in Codex's exec JSON protocol to
// the worker's tool-start stream. Results/reasoning are never arguments.
func (item *codexItem) nativeToolCall() (name, arguments string) {
	var input any
	switch item.Type {
	case "command_execution":
		name, input = "shell", map[string]string{"command": item.Command}
	case "mcp_tool_call":
		name = "mcp__" + item.Server + "__" + item.Tool
		arguments = string(item.Arguments)
		if arguments == "" {
			arguments = "{}"
		}
		return
	case "web_search":
		name, input = "web_search", map[string]string{"query": item.Query}
	case "file_change":
		name, input = "file_change", map[string]any{"changes": item.Changes}
	case "collab_tool_call":
		name = item.Tool
		if name == "" {
			name = "collab_tool_call"
		}
		input = map[string]any{"prompt": item.Prompt, "receiver_thread_ids": item.ReceiverThreadIDs}
	case "todo_list":
		name, input = "update_plan", map[string]any{"items": item.Items}
	default:
		return "", ""
	}
	encoded, _ := json.Marshal(input)
	return name, string(encoded)
}

// toolSummary is the one line the platform shows for a tool start. Codex has
// no human description of a command, so the command itself (without the
// login-shell wrapper) stands in; other items show only their tool name.
func (item *codexItem) toolSummary() string {
	if item.Type != "command_execution" {
		return ""
	}
	return openai.ShortSummary(unwrapShell(item.Command))
}

var shellWrapper = regexp.MustCompile(`^(?:\S*/)?(?:ba|z)?sh\s+-l?c\s+([\s\S]+)$`)

// unwrapShell turns `/bin/bash -lc 'gh run watch 1'` into `gh run watch 1`.
func unwrapShell(command string) string {
	command = strings.TrimSpace(command)
	match := shellWrapper.FindStringSubmatch(command)
	if match == nil {
		return command
	}
	inner := strings.TrimSpace(match[1])
	if len(inner) >= 2 && (inner[0] == '\'' || inner[0] == '"') && inner[len(inner)-1] == inner[0] {
		inner = inner[1 : len(inner)-1]
	}
	return inner
}

// Preserve provider tool fields so non-shell details survive translation too.
func (item *codexItem) UnmarshalJSON(data []byte) error {
	type plain codexItem
	if err := json.Unmarshal(data, (*plain)(item)); err != nil {
		return err
	}
	item.Raw = append(json.RawMessage(nil), data...)
	return nil
}

// codexPlan turns a todo_list item into relay plan items. Codex only reports
// done or not; the first unfinished step is the one being worked on.
func codexPlan(raw json.RawMessage) []openai.PlanItem {
	var items []struct {
		Text      string `json:"text"`
		Completed bool   `json:"completed"`
	}
	if json.Unmarshal(raw, &items) != nil {
		return nil
	}
	plan := make([]openai.PlanItem, 0, len(items))
	current := false
	for _, item := range items {
		if item.Text == "" {
			continue
		}
		status := "completed"
		if !item.Completed {
			status = "pending"
			if !current {
				status, current = "in_progress", true
			}
		}
		plan = append(plan, openai.PlanItem{Text: item.Text, Status: status})
	}
	return plan
}
