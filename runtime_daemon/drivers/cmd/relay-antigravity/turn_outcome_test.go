package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/proc"
)

// fakeConversation is the one the fake CLI starts for a new session.
const fakeConversation = "aaaaaaaa-0000-4000-8000-000000000001"

func bind(t *testing.T, session, conversation string) {
	t.Helper()
	if err := bindings.Set(session, conversation); err != nil {
		t.Fatal(err)
	}
}

// promptText is the text of the nth prompt the CLI was given.
func promptText(t *testing.T, f *fake, n int) string {
	t.Helper()
	prompts := f.params("session/prompt")
	if len(prompts) <= n {
		t.Fatalf("the CLI got %d prompts", len(prompts))
	}
	return prompts[n]["prompt"].([]any)[0].(map[string]any)["text"].(string)
}

// Only a conversation that no longer exists may be given up. A passing
// failure leaves it bound, and the next turn continues it.
func TestResumeFailureKeepsTheConversation(t *testing.T) {
	for name, c := range map[string]struct{ failure, told string }{
		"signed out":  {`err(-32000, "Authentication required")`, "Not logged in"},
		"network":     {`err(-32603, "fetch failed: connection timed out")`, "connection timed out"},
		"CLI crashed": {`sys.exit(3)`, "agy exited before answering"},
	} {
		t.Run(name, func(t *testing.T) {
			f := hookedAgy(t, `    if method == "session/resume" and not os.path.exists(os.environ["FAKE_LOG"] + ".recovered"):
        `+c.failure+`
        continue`)
			bind(t, "s1", fakeConversation)
			body := map[string]any{"stream": true, "session_id": "s1", "working_dir": t.TempDir(), "resume_fallback": "(carried context)", "messages": user("go on")}
			s := summarize(t, post(t, body).Body.String())
			if s.finish != "error" || !strings.Contains(s.text, c.told) || strings.Contains(s.text, staleNotice) {
				t.Fatalf("%+v", s)
			}
			if got := bindings.Get("s1"); got != fakeConversation {
				t.Fatalf("binding=%q", got)
			}
			if len(f.params("session/new")) != 0 || len(f.params("session/prompt")) != 0 {
				t.Fatal("the turn must not go on in another conversation")
			}

			if err := os.WriteFile(f.log+".recovered", nil, 0600); err != nil {
				t.Fatal(err)
			}
			if s := summarize(t, post(t, body).Body.String()); s.finish != "stop" {
				t.Fatalf("%+v", s)
			}
			if len(f.params("session/new")) != 0 || promptText(t, f, 0) != "go on" {
				t.Fatal("the next turn must continue the same conversation")
			}
		})
	}
}

// A model offered at one thinking level is listed under its full slug, which
// the CLI takes as a model but not as an option.
func TestModelWithOneThinkingLevelIsSetByItsFullName(t *testing.T) {
	f := hookedAgy(t, `    if method == "session/set_config_option" and p["configId"] == "model":
        err(-32602, "Unknown model option: " + p["value"])
        continue
    if method == "session/set_model" and p["modelId"] == "gpt-oss-120b-medium":
        ok({})
        continue`)
	rec := post(t, map[string]any{"stream": true, "model": "antigravity/gpt-oss-120b-medium", "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")})
	if s := summarize(t, rec.Body.String()); s.finish != "stop" || !strings.HasSuffix(s.text, "contains a.txt.") {
		t.Fatalf("%+v", s)
	}
	set := f.params("session/set_model")
	if len(set) != 1 || set[0]["modelId"] != "gpt-oss-120b-medium" || set[0]["sessionId"] != fakeConversation {
		t.Fatalf("session/set_model=%v", set)
	}
}

// An answer cut short must not pass for a finished one.
func TestTurnThatStopsEarlySaysSo(t *testing.T) {
	for _, reason := range []string{"max_tokens", "max_turn_requests", "refusal"} {
		t.Run(reason, func(t *testing.T) {
			hookedAgy(t, `    if method == "session/prompt":
        update(p["sessionId"], {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "The first half"}})
        ok({"stopReason": "`+reason+`", "usage": {"inputTokens": 7, "outputTokens": 3, "cachedReadTokens": 0, "cachedWriteTokens": 0}})
        continue`)
			body := map[string]any{"stream": true, "stream_options": map[string]bool{"include_usage": true}, "session_id": "s1", "working_dir": t.TempDir(), "messages": user("hi")}
			s := summarize(t, post(t, body).Body.String())
			if s.finish != "error" || s.text != "The first half\n\n"+errorMarker+"the turn stopped early: "+reason {
				t.Fatalf("%+v", s)
			}
			if s.usage == nil || s.usage.PromptTokens != 7 || s.usage.CompletionTokens != 3 {
				t.Fatalf("what the turn used still counts: %+v", s.usage)
			}
			body["stream"] = false
			if rec := post(t, body); rec.Code != 500 || !strings.Contains(rec.Body.String(), "the turn stopped early: "+reason) {
				t.Fatalf("code=%d body=%s", rec.Code, rec.Body)
			}
		})
	}
}

// The rules directory is read on every turn, so a version that no longer holds
// must leave it.
func TestRulesThatNoLongerHoldAreWithdrawn(t *testing.T) {
	f := newFake(t, "ok")
	work, rules := t.TempDir(), sessionRulesDir("s1")
	turn := func(system string) {
		t.Helper()
		messages := user("hi")
		if system != "" {
			messages = append([]map[string]any{{"role": "system", "content": system}}, messages...)
		}
		post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": work, "messages": messages})
	}
	read := func(name string) string {
		data, _ := os.ReadFile(filepath.Join(rules, name))
		return string(data)
	}
	long := strings.Repeat("policy line\n", 4000)

	turn("Rules v1.")
	turn("Rules v2.")
	if got := read(rulesFile); !strings.HasSuffix(got, "Rules v2.") {
		t.Fatalf("staged=%q", got)
	}
	turn("Rules v1.")
	if onDisk(filepath.Join(rules, rulesFile)) {
		t.Fatalf("back on the first rules, still staged: %q", read(rulesFile))
	}

	turn(long)
	turn("Rules v1.")
	if onDisk(filepath.Join(rules, fullRulesFile)) {
		t.Fatal("back on the first rules, the long ones are still there")
	}
	turn(long) // in force again, so the model has to be told again
	if got := promptText(t, f, 5); !strings.HasPrefix(got, "[Platform notice:") || read(fullRulesFile) != long {
		t.Fatalf("prompt=%q", got)
	}

	turn("")
	if got := read(rulesFile); !strings.Contains(got, "no longer apply") || strings.Contains(got, "Rules v") {
		t.Fatalf("cleared rules are staged as %q", got)
	}
	if onDisk(filepath.Join(rules, fullRulesFile)) {
		t.Fatal("the rules were cleared, the long ones are still there")
	}
	turn(long) // announced before the rules were cleared, but no longer what holds
	if got := promptText(t, f, 7); !strings.HasPrefix(got, "[Platform notice:") || read(fullRulesFile) != long {
		t.Fatalf("prompt=%q", got)
	}
	if onDisk(filepath.Join(rules, rulesFile)) {
		t.Fatalf("the long rules hold, still staged: %q", read(rulesFile))
	}
	resumed := f.params("session/resume")
	if dirs, _ := resumed[len(resumed)-1]["additionalDirectories"].([]any); len(dirs) != 1 || dirs[0] != rules {
		t.Fatalf("the CLI reads %v, not the rules directory", dirs)
	}
}

// ---- forks ----

const groupConversation = "11111111-2222-4333-8444-555555555555"

// boundGroup binds the session "group" to a conversation on this node.
func boundGroup(t *testing.T) {
	t.Helper()
	t.Setenv("HOME", t.TempDir())
	if err := os.MkdirAll(filepath.Dir(conversationDB(groupConversation)), 0700); err != nil {
		t.Fatal(err)
	}
	const seed = `
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("create table trajectory_meta (trajectory_id text primary key, cascade_id text)")
c.execute("insert into trajectory_meta values ('t1', ?)", (sys.argv[2],))
c.commit()
`
	if out, err := exec.Command("python3", "-c", seed, conversationDB(groupConversation), groupConversation).CombinedOutput(); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	bind(t, "group", groupConversation)
}

// heldCopies makes the copy of a conversation wait until release is called;
// copying is there once one has begun.
func heldCopies(t *testing.T) (copying string, release func()) {
	t.Helper()
	python, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 is required")
	}
	dir := t.TempDir()
	copying = filepath.Join(dir, "copying")
	stub := fmt.Sprintf(`#!/bin/sh
if [ "$1" = -I ]; then
  : > '%[1]s/copying'
  while [ ! -e '%[1]s/go' ]; do /bin/sleep 0.02; done
fi
exec '%[2]s' "$@"
`, dir, python)
	if err := os.WriteFile(filepath.Join(dir, "python3"), []byte(stub), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	return copying, func() { _ = os.WriteFile(filepath.Join(dir, "go"), nil, 0600) }
}

// The group is mid-turn: the topic says that it waits, takes its copy only
// once that turn is over, and keeps the group from writing meanwhile.
func TestForkWaitsForTheGroupsTurn(t *testing.T) {
	f := newFake(t, "ok")
	boundGroup(t)
	copying, letCopy := heldCopies(t)
	groupTurnEnds, err := proc.AcquireSession(context.Background(), "group")
	if err != nil {
		t.Fatal(err)
	}
	rec, done := postWatched(context.Background(), map[string]any{"stream": true, "session_id": "topic", "fork_session_id": "group", "working_dir": t.TempDir(),
		"resume_fallback": "(group so far)", "messages": user("continue")})
	t.Cleanup(func() { groupTurnEnds(); letCopy(); <-done })

	soon(t, "the topic says that it waits", func() bool { return strings.Contains(answer(t, rec.body()), forkWaitNotice) })
	for end := time.Now().Add(300 * time.Millisecond); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		if onDisk(copying) || len(f.requests()) > 0 {
			t.Fatal("the topic went on while the group was mid-turn")
		}
	}
	groupTurnEnds()
	soon(t, "the copy begins", func() bool { return onDisk(copying) })
	if release, free := proc.TryAcquireSession("group"); free {
		release()
		t.Fatal("the group could start a turn while its conversation is copied")
	}
	letCopy()
	<-done

	s := summarize(t, rec.body())
	if s.finish != "stop" || strings.Count(s.text, forkWaitNotice) != 1 || !strings.HasPrefix(s.text, forkWaitNotice) || !strings.HasSuffix(s.text, "contains a.txt.") {
		t.Fatalf("%+v", s)
	}
	topic, resumed := bindings.Get("topic"), f.params("session/resume")
	if topic == "" || topic == groupConversation || len(resumed) != 1 || resumed[0]["sessionId"] != topic || len(f.params("session/new")) != 0 {
		t.Fatalf("topic=%q resumed=%v", topic, resumed)
	}
	if release, free := proc.TryAcquireSession("group"); !free {
		t.Fatal("the group must be free again")
	} else {
		release()
	}
}

// The person stops the topic while it waits: the turn ends there and then,
// although the group is still busy, and the group keeps its own turn.
func TestForkStoppedWhileWaitingEndsAtOnce(t *testing.T) {
	f := newFake(t, "ok")
	boundGroup(t)
	groupTurnEnds, err := proc.AcquireSession(context.Background(), "group")
	if err != nil {
		t.Fatal(err)
	}
	ctx, stop := context.WithCancel(context.Background())
	rec, done := postWatched(ctx, map[string]any{"stream": true, "session_id": "topic", "fork_session_id": "group", "working_dir": t.TempDir(), "messages": user("continue")})
	t.Cleanup(func() { stop(); groupTurnEnds(); <-done })
	soon(t, "the topic says that it waits", func() bool { return strings.Contains(answer(t, rec.body()), forkWaitNotice) })

	stop()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("the stopped topic still waits for the group")
	}
	if len(f.params("session/prompt")) != 0 || bindings.Get("topic") != "" {
		t.Fatalf("the stopped topic went on: topic=%q", bindings.Get("topic"))
	}
	if release, free := proc.TryAcquireSession("group"); free {
		release()
		t.Fatal("the group's own turn no longer holds its session")
	}
}

// Without a copy the topic starts on its own, with the platform's account of
// the group. It must never write into the group's conversation instead.
func TestForkThatCannotCopyStartsANewConversation(t *testing.T) {
	for name, spoil := range map[string]func(db string) error{
		"conversation missing":    os.Remove,
		"conversation unreadable": func(db string) error { return os.WriteFile(db, []byte("not a database"), 0600) },
	} {
		if !t.Run(name, func(t *testing.T) {
			f := newFake(t, "ok")
			boundGroup(t)
			if err := spoil(conversationDB(groupConversation)); err != nil {
				t.Fatal(err)
			}
			rec := post(t, map[string]any{"stream": true, "session_id": "topic", "fork_session_id": "group", "working_dir": t.TempDir(),
				"resume_fallback": "(group so far)", "messages": user("continue")})
			if s := summarize(t, rec.Body.String()); s.finish != "stop" || s.text != "The directory contains a.txt." {
				t.Fatalf("%+v", s)
			}
			if len(f.params("session/resume")) != 0 || len(f.params("session/new")) != 1 {
				t.Fatalf("resumed %v", f.params("session/resume"))
			}
			if got := promptText(t, f, 0); !strings.Contains(got, "(group so far)") || !strings.Contains(got, "continue") {
				t.Fatalf("prompt=%q", got)
			}
			if topic, group := bindings.Get("topic"), bindings.Get("group"); topic != fakeConversation || group != groupConversation {
				t.Fatalf("topic=%q group=%q", topic, group)
			}
			release, free := proc.TryAcquireSession("group")
			if !free {
				t.Fatal("the group can no longer take messages")
			}
			release()
		}) {
			return // a group left locked would hang the next case
		}
	}
}

// ---- images in the answer ----

const pngBytes = "\x89PNG\r\n\x1a\n0000000000000000"

func writeFileAt(t *testing.T, path, content string) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

// agyAnswering is a CLI whose every answer is text.
func agyAnswering(t *testing.T, text string) *fake {
	t.Helper()
	quoted, _ := json.Marshal(text)
	return hookedAgy(t, `    if method == "session/prompt":
        update(p["sessionId"], {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": `+string(quoted)+`}})
        ok({"stopReason": "end_turn"})
        continue`)
}

// shownToUser runs a turn and returns its answer, with images as [name].
func shownToUser(t *testing.T, workingDir string) string {
	t.Helper()
	rec := post(t, map[string]any{"stream": true, "session_id": "s1", "working_dir": workingDir, "messages": user("draw")})
	shown := ""
	for _, c := range chunks(t, rec.Body.String()) {
		for _, choice := range c.Choices {
			shown += choice.Delta.ContentString()
			for _, image := range choice.Delta.Images {
				if image.MimeType != "image/png" || image.Data == "" {
					t.Fatalf("image=%+v", image)
				}
				shown += "[" + image.Name + "]"
			}
		}
	}
	return shown
}

// The answer may name any path on the node; only real images of the bot's own
// working directory leave it.
func TestOnlyImagesInTheWorkingDirectoryAreSent(t *testing.T) {
	work := t.TempDir()
	other := writeFileAt(t, filepath.Join(t.TempDir(), "other.png"), pngBytes)
	sibling := writeFileAt(t, filepath.Join(work+"-other", "sibling.png"), pngBytes) // shares the directory's name as a prefix
	writeFileAt(t, filepath.Join(work, "chart.png"), pngBytes)
	writeFileAt(t, filepath.Join(work, "notes.png"), "plain text named like an image")
	writeFileAt(t, filepath.Join(work, "empty.png"), "")
	if err := os.Truncate(writeFileAt(t, filepath.Join(work, "huge.png"), pngBytes), maxImageBytes+1); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(other, filepath.Join(work, "link.png")); err != nil {
		t.Fatal(err)
	}
	up, err := filepath.Rel(work, other)
	if err != nil {
		t.Fatal(err)
	}
	text := "chart ![](chart.png)"
	for _, refused := range []string{other, "file://" + other, up, sibling, "link.png", "notes.png", "empty.png", "huge.png", "https://example.com/a.png", "chart.png"} {
		text += " ![](" + refused + ")" // chart.png a second time: once per turn is enough
	}
	want := strings.Replace(text, "![](chart.png)", "[chart.png]", 1)
	agyAnswering(t, text)
	if got := shownToUser(t, work); got != want {
		t.Fatalf("shown:\n%s\nwant:\n%s", got, want)
	}
}

func TestAtMostNineImagesPerTurn(t *testing.T) {
	work := t.TempDir()
	text, want := "", ""
	for i := range 11 {
		name := fmt.Sprintf("%d.png", i)
		writeFileAt(t, filepath.Join(work, name), pngBytes)
		text += "![](" + name + ")"
		if i < 9 {
			want += "[" + name + "]"
		} else {
			want += "![](" + name + ")"
		}
	}
	agyAnswering(t, text)
	if got := shownToUser(t, work); got != want {
		t.Fatalf("shown %s, want %s", got, want)
	}
}

// Generated images are saved with the CLI's own data, outside the working
// directory. Those of this conversation are sent, those of another are not.
func TestGeneratedImagesOfTheConversationAreSent(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	brain := filepath.Join(home, ".gemini", "antigravity-cli", "brain")
	mine := writeFileAt(t, filepath.Join(brain, fakeConversation, "cat.png"), pngBytes)
	others := writeFileAt(t, filepath.Join(brain, groupConversation, "dog.png"), pngBytes)
	text := "here ![cat](" + mine + ") and ![dog](" + others + ")"
	want := "here [cat.png] and ![dog](" + others + ")"
	f, work := agyAnswering(t, text), t.TempDir()
	for _, turn := range []string{"new conversation", "resumed conversation"} {
		if got := shownToUser(t, work); got != want {
			t.Fatalf("%s: shown %q, want %q", turn, got, want)
		}
	}
	if len(f.params("session/new")) != 1 || len(f.params("session/resume")) != 1 {
		t.Fatal("the second turn should have resumed the conversation")
	}
}
