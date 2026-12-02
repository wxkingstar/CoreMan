package main

import (
	"fmt"
	"strings"

	"clawrelay-api/pkg/openai"
)

// unfinishedCommands follows the shell commands of a turn. `codex exec` keeps
// a command that outlasts its first wait running as a background terminal
// session and lets the turn end while it runs; when exec exits, the command
// is killed (verified on codex-cli 0.167.2: a `sleep 40; echo ... > file`
// started this way never wrote the file). The model may still have said the
// work goes on in the background, so the reply says plainly which commands
// were stopped with the turn.
type unfinishedCommands struct {
	order   []string
	running map[string]string
}

func newUnfinishedCommands() *unfinishedCommands {
	return &unfinishedCommands{running: map[string]string{}}
}

// observe records command_execution starts and completions.
func (u *unfinishedCommands) observe(ev codexEvent) {
	item := ev.Item
	if item == nil || item.Type != "command_execution" || item.ID == "" {
		return
	}
	switch ev.Type {
	case "item.started", "item.updated":
		if item.Status != "" && item.Status != "in_progress" {
			delete(u.running, item.ID)
			return
		}
		if _, seen := u.running[item.ID]; !seen {
			u.order = append(u.order, item.ID)
		}
		u.running[item.ID] = item.Command
	case "item.completed":
		delete(u.running, item.ID)
	}
}

// notice is the line appended to the reply when the turn ended with commands
// still running; "" when every command finished.
func (u *unfinishedCommands) notice() string {
	var lines []string
	for _, id := range u.order {
		command, ok := u.running[id]
		if !ok {
			continue
		}
		lines = append(lines, "- `"+strings.ReplaceAll(openai.Truncate(oneLine(command), 200), "`", "'")+"`")
	}
	if len(lines) == 0 {
		return ""
	}
	return fmt.Sprintf("\n\n⚠️ 这一轮结束时还有 %d 个命令没有跑完，已随这一轮停止（不会在后台继续，也不会再有结果）：\n%s\n",
		len(lines), strings.Join(lines, "\n"))
}

func oneLine(s string) string {
	return strings.Join(strings.Fields(s), " ")
}
