// Package openai contains OpenAI Chat Completions–compatible request/response
// types and helpers shared by every relay binary in this repo. It deliberately
// avoids any backend-specific concepts (no Claude/Codex types here) so each
// relay can build its own translation layer on top.
package openai

import (
	"encoding/json"
	"strings"
)

// ChatCompletionRequest mirrors the OpenAI v1 chat/completions body, plus a
// handful of relay-specific extensions that backends may interpret natively
// or ignore (codex ignores Claude-only fields, and vice versa).
type ChatCompletionRequest struct {
	Model         string          `json:"model"`
	Messages      []ChatMessage   `json:"messages"`
	Stream        bool            `json:"stream,omitempty"`
	StreamOptions *StreamOptions  `json:"stream_options,omitempty"`
	Temperature   *float64        `json:"temperature,omitempty"`
	MaxTokens     *int            `json:"max_tokens,omitempty"`
	TopP          *float64        `json:"top_p,omitempty"`
	Stop          json.RawMessage `json:"stop,omitempty"`
	Tools         []Tool          `json:"tools,omitempty"`
	ToolChoice    json.RawMessage `json:"tool_choice,omitempty"`

	// Relay extensions
	ManagedAssistant bool              `json:"managed_assistant,omitempty"`
	WorkingDir       string            `json:"working_dir,omitempty"`
	EnvVars          map[string]string `json:"env_vars,omitempty"`
	MaxTurns         *int              `json:"max_turns,omitempty"`
	SessionID        string            `json:"session_id,omitempty"`
	Effort           string            `json:"effort,omitempty"` // low/medium/high/xhigh/max
	SystemPromptFile string            `json:"system_prompt_file,omitempty"`
	PermissionMode   string            `json:"permission_mode,omitempty"`
	AllowedTools     string            `json:"allowed_tools,omitempty"` // comma-separated
	AddDirs          []string          `json:"add_dirs,omitempty"`
	Settings         string            `json:"settings,omitempty"`        // JSON string passed verbatim to `claude --settings` (shallow-merged into existing settings.json)
	ResumeFallback   string            `json:"resume_fallback,omitempty"` // turn-block note used only if --resume finds no session and the turn starts a new one
	ForkSessionID    string            `json:"fork_session_id,omitempty"` // session to fork from when session_id does not exist yet; falls back to resume_fallback when it is missing too
	// Background phase (Claude): the asker owning a process kept alive for
	// background tasks, its deadline (Unix seconds), and whether this request
	// may only join such a process (it carries no credentials to start one).
	LiveOwner    string `json:"live_owner,omitempty"`
	LiveDeadline int64  `json:"live_deadline,omitempty"`
	LiveJoin     bool   `json:"live_join,omitempty"`
	// ProviderConfig, when present, overrides this turn's upstream model
	// endpoint and credentials with a platform-bound external provider. The
	// relay registers a loopback proxy for the turn and the CLI only ever sees
	// that proxy's URL and a random placeholder token.
	ProviderConfig *ProviderConfig `json:"provider_config,omitempty"`
	// MaxContextTokens is the platform's context cap for this turn. Relays use
	// it to trigger their CLI's native compaction/proactive rollover before the
	// context grows past what the platform can keep in one model request.
	MaxContextTokens int `json:"max_context_tokens,omitempty"`
}

// Provider protocols understood by relays and the loopback proxy.
const (
	ProviderProtocolAnthropic       = "anthropic"
	ProviderProtocolOpenAIResponses = "openai_responses"
	ProviderProtocolOpenAIChat      = "openai_chat"
)

// ProviderConfig is the platform-issued external model provider for one turn.
// BaseURL, APIKey and ExtraHeaders are authoritative for this turn only: they
// are never written to any CLI configuration file on the node.
type ProviderConfig struct {
	Slug         string            `json:"slug,omitempty"`
	Protocol     string            `json:"protocol"`
	BaseURL      string            `json:"base_url"`
	APIKey       string            `json:"api_key"`
	ModelID      string            `json:"model_id"`
	ExtraHeaders map[string]string `json:"extra_headers,omitempty"`

	// Runtime-only routing state filled by the relay after extproxy registers
	// this turn's loopback route. Never parsed from or written to JSON.
	ProxyBaseURL string `json:"-"`
	ProxyNonce   string `json:"-"`
}

// ProtocolIsOpenAI reports whether the protocol speaks the OpenAI wire API.
func (c *ProviderConfig) ProtocolIsOpenAI() bool {
	return c != nil && (c.Protocol == ProviderProtocolOpenAIResponses || c.Protocol == ProviderProtocolOpenAIChat)
}

type StreamOptions struct {
	IncludeUsage bool `json:"include_usage"`
}

type Tool struct {
	Type     string       `json:"type"`
	Function ToolFunction `json:"function"`
}

type ToolFunction struct {
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Parameters  json.RawMessage `json:"parameters,omitempty"`
}

type ChatMessage struct {
	Role       string          `json:"role"`
	Content    json.RawMessage `json:"content"`
	ToolCalls  []ToolCall      `json:"tool_calls,omitempty"`
	ToolCallID string          `json:"tool_call_id,omitempty"`
	Name       string          `json:"name,omitempty"`
	Thinking   string          `json:"thinking,omitempty"`
	// Images is a relay extension: pictures the turn shows the user, in stream order.
	Images []*Image `json:"images,omitempty"`
	// Plan is a relay extension: the turn's whole task list, sent again each
	// time it changes (the latest one wins).
	Plan []PlanItem `json:"plan,omitempty"`
}

// PlanItem is one step of the agent's own task list.
type PlanItem struct {
	Text string `json:"text"`
	// Status is pending, in_progress or completed.
	Status string `json:"status"`
}

// Image is one picture carried in a stream delta; Data is base64.
type Image struct {
	Name     string `json:"name"`
	MimeType string `json:"mime_type"`
	Alt      string `json:"alt,omitempty"`
	Data     string `json:"data"`
}

type ToolCall struct {
	ID       string           `json:"id"`
	Type     string           `json:"type"`
	Function ToolCallFunction `json:"function"`
	// Summary is a CoreMan extension: one short, human line saying what the
	// tool is doing (e.g. Bash's description). Older platforms ignore it.
	Summary string `json:"x_summary,omitempty"`
	// Target is a CoreMan extension: what the call acts on (a file path, a
	// search pattern, a URL), kept by the platform as the turn's tool trace.
	// Never tool output. Older platforms ignore it.
	Target string `json:"x_target,omitempty"`
}

// ToolSummaryRunes caps a tool summary; it is shown in a one-line status.
const ToolSummaryRunes = 80

// ShortSummary keeps the first non-empty line of text, capped for a status line.
func ShortSummary(text string) string {
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		runes := []rune(line)
		if len(runes) > ToolSummaryRunes {
			return string(runes[:ToolSummaryRunes-1]) + "…"
		}
		return line
	}
	return ""
}

type ToolCallFunction struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

// NewChatMessage constructs a ChatMessage with a string content payload.
// The content is JSON-encoded so multipart variants can also fit in the same
// json.RawMessage slot.
func NewChatMessage(role, content string) *ChatMessage {
	raw, _ := json.Marshal(content)
	return &ChatMessage{Role: role, Content: raw}
}

// ContentString returns the textual portion of a message, transparently
// handling either a bare string content or an OpenAI multipart array
// (`[{"type":"text","text":"..."}]`).
func (m *ChatMessage) ContentString() string {
	if len(m.Content) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(m.Content, &s); err == nil {
		return s
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(m.Content, &parts); err == nil {
		var texts []string
		for _, p := range parts {
			if p.Type == "text" && p.Text != "" {
				texts = append(texts, p.Text)
			}
		}
		return strings.Join(texts, "")
	}
	return string(m.Content)
}

type ChatCompletionResponse struct {
	ID      string                 `json:"id"`
	Object  string                 `json:"object"`
	Created int64                  `json:"created"`
	Model   string                 `json:"model"`
	Choices []ChatCompletionChoice `json:"choices"`
	Usage   *UsageInfo             `json:"usage,omitempty"`
	// XRelayError marks chunks whose content is a relay-generated error
	// message (startup failure, worker crash) rather than model output. The
	// stream still finishes with the standard finish_reason="stop" for OpenAI
	// client compatibility; downstreams that know this extension (API client)
	// can log the turn as an error instead of a success, while unknown clients
	// simply ignore the field.
	XRelayError bool `json:"x_relay_error,omitempty"`
	// XRateLimits rides on the final usage chunk: the subscription quota the
	// CLI reported during this request, so the platform can store it per turn.
	XRateLimits any `json:"x_rate_limits,omitempty"`
	// XActualModel is an observed execution model, independent of the requested model.
	XActualModel string `json:"x_actual_model,omitempty"`
}

type ChatCompletionChoice struct {
	Index        int          `json:"index"`
	Message      *ChatMessage `json:"message,omitempty"`
	Delta        *ChatMessage `json:"delta,omitempty"`
	FinishReason *string      `json:"finish_reason"`
}

type PromptTokensDetails struct {
	CachedTokens        int `json:"cached_tokens"`
	CacheCreationTokens int `json:"cache_creation_tokens,omitempty"`
}

// UsageInfo is the OpenAI-shaped usage block. prompt_tokens here represents
// total input tokens *including* cached/reused tokens; PromptTokensDetails
// breaks out how many were served from cache.
type UsageInfo struct {
	PromptTokens        int                  `json:"prompt_tokens"`
	CompletionTokens    int                  `json:"completion_tokens"`
	TotalTokens         int                  `json:"total_tokens"`
	PromptTokensDetails *PromptTokensDetails `json:"prompt_tokens_details,omitempty"`
	// ContextTokens rides on the final usage as x_context_tokens: the context
	// occupancy of the turn's LAST model request (input + cache read + cache
	// creation), never the sum of every step/tool call in the turn. The
	// platform uses it as the hard backstop for rolling a session over.
	ContextTokens int `json:"x_context_tokens,omitempty"`
}

type ModelListResponse struct {
	Object string      `json:"object"`
	Data   []ModelInfo `json:"data"`
}

type ModelInfo struct {
	ID      string `json:"id"`
	Object  string `json:"object"`
	Created int64  `json:"created"`
	OwnedBy string `json:"owned_by"`
}
