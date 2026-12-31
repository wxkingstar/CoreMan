package main

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"

	"clawrelay-api/pkg/openai"
)

// threadConfig is everything a turn overrides in codex's configuration: its MCP
// servers with their credentials, and the variables of its commands. It travels
// in thread/start and thread/resume, never in the process's environment or on
// its command line, so a kept process holds nothing the next turn cannot replace.
func threadConfig(req *openai.ChatCompletionRequest, mounts []platformMCP, skills []codexMCP, literals map[string]string, threadID string) map[string]any {
	env := turnEnv(req.EnvVars)
	for key, value := range literals {
		env[key] = value
	}
	config := map[string]any{"shell_environment_policy.set": env}
	if req.Effort != "" {
		config["model_reasoning_effort"] = req.Effort
	}
	if maxContextTokens := maxContextTokensOf(req); maxContextTokens > 0 && !inCompactionCooldown(threadID) {
		config["model_auto_compact_token_limit"] = maxContextTokens
	}
	var dirs []string
	for _, dir := range req.AddDirs {
		if dir != "" {
			dirs = append(dirs, dir)
		}
	}
	if len(dirs) > 0 {
		config["sandbox_workspace_write.writable_roots"] = dirs
	}
	for _, m := range mounts {
		config["mcp_servers."+m.name] = m.config(env)
	}
	for _, m := range skills {
		config["mcp_servers."+m.name] = m.config(env)
	}
	return config
}

func (m platformMCP) config(env map[string]string) map[string]any {
	if m.url == "" {
		return map[string]any{"url": disabledMCPURL, "enabled": false}
	}
	config := map[string]any{"url": m.url, "enabled": true, "http_headers": map[string]string{"Authorization": "Bearer " + env[m.tokenEnv]}}
	if m.timeoutSec > 0 {
		config["tool_timeout_sec"] = m.timeoutSec
	}
	return config
}

// config resolves the server's variables from the turn's, else from the node's
// environment; an unset one is left out, as codex does.
func (m codexMCP) config(env map[string]string) map[string]any {
	lookup := func(key string) (string, bool) {
		if value, ok := env[key]; ok {
			return value, true
		}
		return os.LookupEnv(key)
	}
	if m.command != "" {
		vars := map[string]string{}
		for _, key := range m.envVars {
			if value, ok := lookup(key); ok {
				vars[key] = value
			}
		}
		config := map[string]any{"command": m.command, "env": vars}
		if len(m.args) > 0 {
			config["args"] = m.args
		}
		if m.cwd != "" {
			config["cwd"] = m.cwd
		}
		return config
	}
	headers := map[string]string{}
	for header, value := range m.headers {
		headers[header] = value
	}
	for header, key := range m.envHeaders {
		if value, ok := lookup(key); ok {
			headers[header] = value
		}
	}
	if value, ok := lookup(m.bearerVar); ok && m.bearerVar != "" {
		headers["Authorization"] = "Bearer " + value
	}
	config := map[string]any{"url": m.url}
	if len(headers) > 0 {
		config["http_headers"] = headers
	}
	return config
}

// turnScope identifies who a turn is for and what it may reach, apart from the
// values of its credentials, which are new every turn. Only a turn of the same
// scope may use a kept process. "" when the person is not known.
func turnScope(req *openai.ChatCompletionRequest, turn *appTurn) string {
	env := req.EnvVars
	person := []string{env["COREMAN_PLATFORM"], env["COREMAN_PLATFORM_USER_ID"], env["COREMAN_USER_SUBJECT"], env["COREMAN_USER_LOGIN"]}
	if person[1] == "" && person[2] == "" && person[3] == "" {
		return ""
	}
	shape := map[string]any{}
	for key, value := range turn.Config {
		switch value := value.(type) {
		case map[string]string: // the commands' variables
			shape[key] = sortedKeys(value)
		case map[string]any: // an MCP server
			server := map[string]any{}
			for field, setting := range value {
				if secrets, ok := setting.(map[string]string); ok { // env, http_headers
					setting = sortedKeys(secrets)
				}
				server[field] = setting
			}
			shape[key] = server
		default:
			shape[key] = value
		}
	}
	raw, err := json.Marshal([]any{person, req.WorkingDir, turn.TempDir, turn.Model, turn.Sandbox, shape})
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%x", sha256.Sum256(raw))
}
