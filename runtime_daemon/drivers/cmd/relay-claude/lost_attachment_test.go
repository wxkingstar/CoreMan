package main

import (
	"encoding/json"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
)

func TestLostAttachmentsAreMentioned(t *testing.T) {
	content := json.RawMessage(`[{"type":"text","text":"sum this up"},
		{"type":"file_url","file_url":{"url":"data:text/plain;base64,***","filename":"plan.txt"}},
		{"type":"image_url","image_url":{"url":"data:image/png;base64,***"}}]`)
	messages := []openai.ChatMessage{{Role: "user", Content: content}}
	dir := t.TempDir()
	blocks, _, _ := buildPromptFromMessages(messages, dir)
	fresh := blocks[0].Text
	latest := fresh
	for _, prompt := range []string{fresh, latest} {
		if !strings.Contains(prompt, "sum this up") || !strings.Contains(prompt, "plan.txt") || strings.Count(prompt, "图片") != 1 {
			t.Errorf("the model is not told what is missing: %q", prompt)
		}
	}
}
