package main

import (
	"encoding/json"
	"strings"

	"clawrelay-api/pkg/openai"
)

// claudeEvent is one parsed line of `claude --output-format stream-json`.
// The CLI emits a stream of these events: init/system, assistant (with content
// blocks), stream_event (Anthropic Messages-API style sub-events) and result.
type claudeEvent struct {
	Type    string          `json:"type"`
	Subtype string          `json:"subtype,omitempty"`
	Message json.RawMessage `json:"message,omitempty"`
	Event   json.RawMessage `json:"event,omitempty"` // for stream_event wrapper
	// IsError marks a failed result (paired with subtype error_max_turns /
	// error_during_execution); Result then carries the error explanation
	// instead of the final assistant text.
	IsError bool         `json:"is_error,omitempty"`
	Result  string       `json:"result,omitempty"`
	Usage   *claudeUsage `json:"usage,omitempty"`
	// ModelUsage rolls up sub-agent (Task tool) tokens; when present, prefer
	// it over Usage which only counts the main agent.
	ModelUsage   map[string]claudeModelUsage `json:"modelUsage,omitempty"`
	TotalCostUSD float64                     `json:"total_cost_usd,omitempty"`
	// RateLimitInfo is set on `rate_limit_event` lines (subscription accounts).
	RateLimitInfo   json.RawMessage `json:"rate_limit_info,omitempty"`
	ParentToolUseID string          `json:"parent_tool_use_id,omitempty"`
	// UUID is the transcript entry of an assistant message; the last one of a
	// finished turn is where a fork of the session ends (see fork.go).
	UUID string `json:"uuid,omitempty"`
	// IsReplay marks the echo of a message we wrote to stdin.
	IsReplay bool `json:"isReplay,omitempty"`
	// MCPServers is set on `system`/`init` lines: every mounted MCP server and
	// whether the CLI connected to it before the turn started.
	MCPServers []mcpServerStatus `json:"mcp_servers,omitempty"`
}

type mcpServerStatus struct {
	Name   string `json:"name"`
	Status string `json:"status"`
}

// platformMCPs keeps the servers CoreMan mounts (see buildClaudeArgs); the
// bot's own servers are not the platform's to report.
func platformMCPs(servers []mcpServerStatus) []mcpServerStatus {
	var out []mcpServerStatus
	for _, s := range servers {
		if strings.HasPrefix(s.Name, "coreman_") || strings.HasPrefix(s.Name, openai.SystemMCPName("")) {
			out = append(out, s)
		}
	}
	return out
}

// Main assistant events identify the model Claude actually used. Child-tool
// messages and the configured request model cannot identify the main reply.
func (ev claudeEvent) observedModel() string {
	if ev.ParentToolUseID != "" {
		return ""
	}
	message := ev.Message
	switch ev.Type {
	case "assistant":
	case "stream_event":
		var start struct {
			Type    string          `json:"type"`
			Message json.RawMessage `json:"message"`
		}
		if json.Unmarshal(ev.Event, &start) != nil || start.Type != "message_start" {
			return ""
		}
		message = start.Message
	default:
		return ""
	}
	var fields struct {
		Model string `json:"model"`
	}
	if json.Unmarshal(message, &fields) == nil && fields.Model != "<synthetic>" {
		return fields.Model
	}
	return ""
}

type claudeModelUsage struct {
	InputTokens              int `json:"inputTokens"`
	OutputTokens             int `json:"outputTokens"`
	CacheCreationInputTokens int `json:"cacheCreationInputTokens"`
	CacheReadInputTokens     int `json:"cacheReadInputTokens"`
	// CostUSD is per-model cost. Present even on SIGINT-aborted turns (claude
	// 2.1.199: result subtype=error_during_execution has bare usage all-zero but
	// modelUsage entries carry real tokens AND costUSD).
	CostUSD float64 `json:"costUSD"`
}

// streamAPIEvent mirrors the inner event of a stream_event wrapper, matching
// Anthropic's Messages API streaming events.
type streamAPIEvent struct {
	Type         string          `json:"type"`
	Index        int             `json:"index,omitempty"`
	Delta        json.RawMessage `json:"delta,omitempty"`
	ContentBlock json.RawMessage `json:"content_block,omitempty"`
}

type streamContentBlock struct {
	Type string `json:"type"` // "text" or "tool_use"
	ID   string `json:"id,omitempty"`
	Name string `json:"name,omitempty"`
}

type streamTextDelta struct {
	Type        string `json:"type"` // text_delta, input_json_delta, thinking_delta
	Text        string `json:"text,omitempty"`
	PartialJSON string `json:"partial_json,omitempty"`
	Thinking    string `json:"thinking,omitempty"`
}

// nativeToolCall accumulates a tool_use block while it streams.
type nativeToolCall struct {
	ID   string
	Name string
	Args strings.Builder
}

type claudeMessage struct {
	ID      string          `json:"id,omitempty"`
	Content []claudeContent `json:"content"`
	Usage   *claudeUsage    `json:"usage,omitempty"`
}

// assistantMessageContext returns one assistant message's single-request
// context occupancy (input + cache read + cache creation), or 0 when the
// message carries no usage block.
func assistantMessageContext(message json.RawMessage) int {
	if len(message) == 0 {
		return 0
	}
	var msg claudeMessage
	if json.Unmarshal(message, &msg) != nil || msg.Usage == nil {
		return 0
	}
	return msg.Usage.InputTokens + msg.Usage.CacheReadInputTokens + msg.Usage.CacheCreationInputTokens
}

// lastAssistantContext returns the context occupancy of the last main-chain
// assistant message in events, never the sum of every step (tool calls each
// resend the growing context, so summing would over-report by a multiple).
// Subagent messages (parent_tool_use_id set) describe another context and are
// skipped.
func lastAssistantContext(events []claudeEvent) int {
	used := 0
	for i := range events {
		if events[i].Type != "assistant" || events[i].ParentToolUseID != "" {
			continue
		}
		if v := assistantMessageContext(events[i].Message); v > 0 {
			used = v
		}
	}
	return used
}

type claudeContent struct {
	ID    string          `json:"id,omitempty"`
	Type  string          `json:"type"`
	Text  string          `json:"text,omitempty"`
	Name  string          `json:"name,omitempty"`
	Input json.RawMessage `json:"input,omitempty"`
}

type claudeUsage struct {
	InputTokens              int `json:"input_tokens"`
	OutputTokens             int `json:"output_tokens"`
	CacheCreationInputTokens int `json:"cache_creation_input_tokens,omitempty"`
	CacheReadInputTokens     int `json:"cache_read_input_tokens,omitempty"`
}

// perModelCounts 把 result 的 modelUsage 转成 stats.RecordTurn 的输入；
// modelUsage 为空时回退单条 {fallbackModel: bare usage + totalCost}。
// 用于 V1（每请求进程）与 ephemeral：这些进程只活一轮，result 里的数字天然是
// per-turn 值，直接按实际消费的模型归属（子代理/Task 工具可能用别的模型）。
func perModelCounts(ev *claudeEvent, fallbackModel string) map[string]openai.TokenCounts {
	if ev == nil {
		return nil
	}
	if len(ev.ModelUsage) > 0 {
		out := make(map[string]openai.TokenCounts, len(ev.ModelUsage))
		var costSum float64
		for model, mu := range ev.ModelUsage {
			out[model] = openai.TokenCounts{
				Input:         mu.InputTokens,
				Output:        mu.OutputTokens,
				CacheCreation: mu.CacheCreationInputTokens,
				CacheRead:     mu.CacheReadInputTokens,
				CostUSD:       mu.CostUSD,
			}
			costSum += mu.CostUSD
		}
		// 兜底：某些 CLI 版本的 modelUsage 条目不带 costUSD——不能让成本静默
		// 归零，把顶层 total_cost_usd 归到 fallbackModel 名下。
		if costSum == 0 && ev.TotalCostUSD > 0 {
			fc := out[fallbackModel]
			fc.CostUSD = ev.TotalCostUSD
			out[fallbackModel] = fc
		}
		return out
	}
	if ev.Usage == nil {
		return nil
	}
	return map[string]openai.TokenCounts{
		fallbackModel: {
			Input:         ev.Usage.InputTokens,
			Output:        ev.Usage.OutputTokens,
			CacheCreation: ev.Usage.CacheCreationInputTokens,
			CacheRead:     ev.Usage.CacheReadInputTokens,
			CostUSD:       ev.TotalCostUSD,
		},
	}
}

// effectiveUsage returns the token usage to report for a result event. When
// modelUsage is present (Claude Code >= 2.x), it is the source of truth as
// it sums main + sub-agents (Task tool). Older CLI versions omit modelUsage,
// in which case usage is the main-agent figure.
func effectiveUsage(ev *claudeEvent) *claudeUsage {
	if ev == nil {
		return nil
	}
	if len(ev.ModelUsage) == 0 {
		return ev.Usage
	}
	var out claudeUsage
	for _, mu := range ev.ModelUsage {
		out.InputTokens += mu.InputTokens
		out.OutputTokens += mu.OutputTokens
		out.CacheCreationInputTokens += mu.CacheCreationInputTokens
		out.CacheReadInputTokens += mu.CacheReadInputTokens
	}
	return &out
}
