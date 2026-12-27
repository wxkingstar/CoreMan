package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/proc"
)

// entryCLI stands in for either generation of the CLI. Every command goes to
// calls.txt; a run leaves what it was given in <name>.<number> and answers in the
// session it was told to continue, except ses_dead, which 1.x does not find.
const entryCLI = `here=$(dirname "$0")
echo "$*" >> "$here/calls.txt"
if [ "$1" = serve ]; then FAKE_OPENCODE_DIR="$here" exec '%s' "$@"; fi
[ "$1" = run ] || { pwd >> "$here/dirs.txt"; exit 0; }
n=1; while [ -e "$here/stdin.$n" ]; do n=$((n+1)); done
printf '%%s\n' "$@" > "$here/args.$n"
cat > "$here/stdin.$n"
pwd > "$here/dir.$n"
echo "$MY_VAR" > "$here/var.$n"
rules=$(printf '%%s' "$OPENCODE_CONFIG_CONTENT" | sed -n 's/.*"instructions":\["\([^"]*\)"\].*/\1/p')
printf '%%s' "$rules" > "$here/rulesfile.$n"
[ -z "$rules" ] || cat "$rules" > "$here/rules.$n"
session=ses_new; previous=
for a in "$@"; do [ "$previous" = --session ] && session=$a; previous=$a; done
if [ $session = ses_dead ]; then echo 'Error: Session not found' >&2; exit 1; fi
echo '{"type":"step_start","sessionID":"'$session'","part":{"type":"step-start"}}'
echo '{"type":"text","sessionID":"'$session'","part":{"type":"text","messageID":"msg_'$n'","text":"answer '$n'"}}'
echo '{"type":"step_finish","sessionID":"'$session'","part":{"reason":"stop","tokens":{"input":3,"output":2,"cache":{}}}}'
`

// entryBench sends requests to the chat endpoint of a driver set up as main does.
type entryBench struct {
	t         *testing.T
	dir, work string // of the fake CLI, of the bot
}

func newEntryBench(t *testing.T, major int) *entryBench {
	t.Helper()
	useGeneration(t, major)
	dir := fakeOpencode(t, fmt.Sprintf(entryCLI, os.Args[0]))
	withSessionState(t)
	bindings = newSessionMap(sessionStore.AbsDir())
	// No database unless the test makes one, and never the developer's own.
	t.Setenv("XDG_DATA_HOME", t.TempDir())
	t.Setenv("OPENCODE_DB", "")
	t.Setenv(seatHomeEnv, "")
	work, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return &entryBench{t: t, dir: dir, work: work}
}

func said(role, text string) map[string]any { return map[string]any{"role": role, "content": text} }

func (b *entryBench) send(body map[string]any) *httptest.ResponseRecorder {
	b.t.Helper()
	raw, _ := json.Marshal(body)
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewReader(raw)))
	return rec
}

// saw is what the n-th run found; "" when it left no such record.
func (b *entryBench) saw(name string, n int) string {
	data, _ := os.ReadFile(filepath.Join(b.dir, fmt.Sprint(name, ".", n)))
	return strings.TrimSuffix(string(data), "\n")
}

func (b *entryBench) calls() []string {
	data, _ := os.ReadFile(filepath.Join(b.dir, "calls.txt"))
	return strings.Split(strings.TrimSpace(string(data)), "\n")
}

// answerOf reads a streamed answer, or a whole one put in a single frame.
func answerOf(t *testing.T, body string) (text, finish, model string, usage *openai.UsageInfo) {
	t.Helper()
	for _, c := range chunks(t, body) {
		if c.Usage != nil {
			usage = c.Usage
		}
		for _, choice := range c.Choices {
			for _, m := range []*openai.ChatMessage{choice.Delta, choice.Message} {
				if m != nil {
					text += m.ContentString()
				}
			}
			if choice.FinishReason != nil {
				finish, model = *choice.FinishReason, c.XActualModel
			}
		}
	}
	return text, finish, model, usage
}

func TestChatRequestsContinueTheSessionUnderCurrentRules(t *testing.T) {
	for _, major := range []int{1, 2} {
		t.Run(fmt.Sprint(major, ".x"), func(t *testing.T) {
			b := newEntryBench(t, major)
			request := func(rules string, includeUsage bool, history ...map[string]any) map[string]any {
				return map[string]any{
					"stream": true, "stream_options": map[string]bool{"include_usage": includeUsage}, "model": "opencode/opencode-go/glm-5.3",
					"session_id": "client", "working_dir": b.work, "env_vars": map[string]string{"MY_VAR": "from-bot"},
					"messages": append([]map[string]any{said("system", rules)}, history...),
				}
			}
			text, finish, _, usage := answerOf(t, b.send(request("RULES-ONE", true, said("user", "first"))).Body.String())
			if text != "answer 1" || finish != "stop" || usage == nil || usage.PromptTokens != 3 || usage.CompletionTokens != 2 {
				t.Fatalf("text=%q finish=%q usage=%+v", text, finish, usage)
			}
			if b.saw("rules", 1) != "RULES-ONE" || b.saw("stdin", 1) != "User: first" || b.saw("dir", 1) != b.work || b.saw("var", 1) != "from-bot" {
				t.Fatalf("rules=%q stdin=%q dir=%q var=%q", b.saw("rules", 1), b.saw("stdin", 1), b.saw("dir", 1), b.saw("var", 1))
			}
			if args := b.saw("args", 1); strings.Contains(args, "--session") || !strings.Contains(args, "--model\nopencode-go/glm-5.3") {
				t.Fatalf("args=%q", args)
			}

			// The CLI remembers the conversation: only the new message goes to it, but the rules are today's.
			text, finish, _, usage = answerOf(t, b.send(request("RULES-TWO", false, said("user", "first"), said("assistant", "answer 1"), said("user", "second"))).Body.String())
			if text != "answer 2" || finish != "stop" || usage != nil {
				t.Fatalf("text=%q finish=%q usage=%+v", text, finish, usage)
			}
			if args := b.saw("args", 2); !strings.Contains(args, "--session\nses_new\n") {
				t.Fatalf("args=%q", args)
			}
			if b.saw("rules", 2) != "RULES-TWO" || b.saw("stdin", 2) != "second" {
				t.Fatalf("rules=%q stdin=%q", b.saw("rules", 2), b.saw("stdin", 2))
			}
		})
	}
}

func TestChatRequestWithoutStreamOrSession(t *testing.T) {
	b := newEntryBench(t, 1)
	rec := b.send(map[string]any{"messages": []map[string]any{said("system", "RULES"), said("user", "hi")}})
	var resp openai.ChatCompletionResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("%v: %s", err, rec.Body)
	}
	if rec.Code != 200 || rec.Header().Get("Content-Type") != "application/json" || resp.Object != "chat.completion" || len(resp.Choices) != 1 ||
		resp.Choices[0].Message.ContentString() != "answer 1" || resp.Usage == nil || resp.Usage.CompletionTokens != 2 {
		t.Fatalf("%d %s", rec.Code, rec.Body)
	}
	if args := b.saw("args", 1); !strings.Contains(args, "--model\n"+strings.TrimPrefix(defaultModel, "opencode/")) {
		t.Fatalf("args=%q", args)
	}
	// Rules may hold private context: without a session nobody would clean them up later.
	if b.saw("rules", 1) != "RULES" {
		t.Fatalf("rules=%q", b.saw("rules", 1))
	}
	if _, err := os.Stat(b.saw("rulesfile", 1)); !os.IsNotExist(err) {
		t.Fatal("the rules outlive the request")
	}
}

func TestChatRequestsThatCannotRunAreRefused(t *testing.T) {
	b := newEntryBench(t, 1)
	for _, c := range []struct {
		method, body string
		code         int
	}{
		{"GET", "", 405}, {"POST", "{", 400}, {"POST", `{"session_id":"s","messages":[]}`, 400}, {"OPTIONS", "", 200},
	} {
		rec := httptest.NewRecorder()
		chatCompletionsHandler(rec, httptest.NewRequest(c.method, "/v1/chat/completions", strings.NewReader(c.body)))
		if rec.Code != c.code {
			t.Errorf("%s %q: %d", c.method, c.body, rec.Code)
		}
	}
	if b.saw("args", 1) != "" {
		t.Error("the CLI ran")
	}
}

// 1.x says itself that a session is gone; for 2.x, which would quietly open an
// empty one under the same ID, the driver looks in the database first.
func TestChatRequestForALostSessionStartsOver(t *testing.T) {
	history := []map[string]any{said("system", "RULES"),
		{"role": "user", "content": []map[string]any{{"type": "text", "text": "first"}, {"type": "file_url", "file_url": map[string]string{"url": "data:text/plain;base64,b2xk", "filename": "old.md"}}}},
		said("assistant", "one"), said("user", "second")}
	for i := range 8 {
		major, stream, fallback := 1+i%2, i&2 == 0, []string{"", "- carried over"}[i/4]
		t.Run(fmt.Sprintf("%d.x stream=%v fallback=%v", major, stream, fallback != ""), func(t *testing.T) {
			b := newEntryBench(t, major)
			run := 2 // the first run finds nothing
			if major == 2 {
				needSQLite(t)
				run = 1
				db := filepath.Join(t.TempDir(), "opencode.db")
				t.Setenv("OPENCODE_DB", db)
				seedDB(t, db, `CREATE TABLE session_v2 (id TEXT PRIMARY KEY); INSERT INTO session_v2 VALUES ('ses_kept');`)
			}
			if err := bindings.Set("client", "ses_dead"); err != nil {
				t.Fatal(err)
			}
			request := map[string]any{"stream": stream, "session_id": "client", "working_dir": b.work, "env_vars": map[string]string{"MY_VAR": "from-bot"}, "messages": history}
			request["resume_fallback"] = fallback
			body := b.send(request).Body.String()
			if !stream {
				body = "data: " + body
			}
			text, finish, _, _ := answerOf(t, body)
			if want := map[bool]string{true: staleSessionNotice, false: ""}[fallback == ""] + fmt.Sprint("answer ", run); text != want || finish != "stop" {
				t.Fatalf("text=%q finish=%q, want %q", text, finish, want)
			}
			args := b.saw("args", run)
			if strings.Contains(args, "--session") || b.saw("args", run+1) != "" {
				t.Fatalf("args=%q", args)
			}
			// The files of the replayed history come along.
			if _, file, _ := strings.Cut(args, "--file\n"); !strings.HasPrefix(file, filepath.Join(b.work, ".relay_uploads", "client")+"/") {
				t.Fatalf("args=%q", args)
			}
			if stdin := b.saw("stdin", run); !strings.Contains(stdin, "User: first\n\nAssistant: one\n\nUser: ") || !strings.Contains(stdin, "second") || !strings.Contains(stdin, fallback) {
				t.Fatalf("stdin=%q", stdin)
			}
			if b.saw("rules", run) != "RULES" || b.saw("dir", run) != b.work || b.saw("var", run) != "from-bot" || bindings.Get("client") != "ses_new" {
				t.Fatalf("rules=%q dir=%q var=%q binding=%q", b.saw("rules", run), b.saw("dir", run), b.saw("var", run), bindings.Get("client"))
			}

			// One that is there goes on.
			if err := bindings.Set("client", "ses_kept"); err != nil {
				t.Fatal(err)
			}
			delete(request, "resume_fallback")
			b.send(request)
			if args := b.saw("args", run+1); !strings.Contains(args, "--session\nses_kept") || b.saw("stdin", run+1) != "second" {
				t.Fatalf("args=%q", args)
			}
		})
	}
}

// Two turns at once in one session would write over each other's conversation.
// A request that gives up while it waits must not have started anything.
func TestChatRequestWaitsForTheTurnBefore(t *testing.T) {
	b := newEntryBench(t, 1)
	before, err := proc.AcquireSession(context.Background(), "client")
	if err != nil {
		t.Fatal(err)
	}
	defer before()
	left, leave := context.WithCancel(context.Background())
	leave()
	const body = `{"stream":true,"session_id":"client","messages":[{"role":"user","content":"hi"}]}`
	rec := httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)).WithContext(left))
	if rec.Body.Len() > 0 || b.saw("args", 1) != "" {
		t.Fatalf("it did not wait: %s", rec.Body)
	}
	before()
	rec = httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
	if text, _, _, _ := answerOf(t, rec.Body.String()); text != "answer 1" {
		t.Fatal(rec.Body)
	}
}

// Without the platform's rules the bot would answer as anyone; it does not.
func TestChatRequestFailsWhenItsRulesCannotBeStaged(t *testing.T) {
	b := newEntryBench(t, 1)
	inTheWay := filepath.Join(sessionStore.AbsDir(), "client", "coreman_rules.md", "x")
	if err := os.MkdirAll(inTheWay, 0700); err != nil {
		t.Fatal(err)
	}
	rec := b.send(map[string]any{"stream": true, "session_id": "client", "messages": []map[string]any{said("system", "RULES"), said("user", "hi")}})
	if rec.Code != 500 || b.saw("args", 1) != "" {
		t.Fatalf("%d %s", rec.Code, rec.Body)
	}
}

// A runtime switch leaves the conversation's export next to its binding; it has
// to be in the database before the run that continues it.
func TestCarriedSessionIsImportedBeforeTheTurn(t *testing.T) {
	for major, importing := range map[int]string{1: "import %s", 2: "session import %s --standalone"} {
		t.Run(fmt.Sprint(major, ".x"), func(t *testing.T) {
			b := newEntryBench(t, major)
			if err := bindings.Set("client", "ses_moved"); err != nil {
				t.Fatal(err)
			}
			carried := filepath.Join(sessionStore.AbsDir(), "client", carriedFile)
			if err := os.WriteFile(carried, []byte(`{"info":{"id":"ses_moved"},"messages":[]}`), 0600); err != nil {
				t.Fatal(err)
			}
			for range 2 {
				b.send(map[string]any{"stream": true, "session_id": "client", "working_dir": b.work, "messages": []map[string]any{said("user", "go on")}})
			}
			var order []string
			for _, call := range b.calls() {
				if !strings.HasPrefix(call, "serve ") {
					order = append(order, call)
				}
			}
			if len(order) != 3 || order[0] != fmt.Sprintf(importing, carried) || !strings.HasPrefix(order[1], "run ") || !strings.HasPrefix(order[2], "run ") {
				t.Fatalf("calls=%q", order)
			}
			// opencode files a session under the project it is in.
			if dirs, _ := os.ReadFile(filepath.Join(b.dir, "dirs.txt")); string(dirs) != b.work+"\n" {
				t.Fatalf("imported in %q", dirs)
			}
			if args := b.saw("args", 1); !strings.Contains(args, "--session\nses_moved\n") {
				t.Fatalf("args=%q", args)
			}
		})
	}
}

// All seats of 2.x share one database, so the turn itself makes the current
// seat's key the active one; without that a switched seat goes on using the old one.
func TestTurnRunsOnTheCurrentSeat(t *testing.T) {
	b := newEntryBench(t, 2)
	seat := t.TempDir()
	t.Setenv(seatHomeEnv, seat)
	if err := os.Mkdir(filepath.Join(seat, "opencode"), 0700); err != nil {
		t.Fatal(err)
	}
	for n, key := range []string{"sk-seat-one", "sk-seat-number-two"} {
		if err := os.WriteFile(filepath.Join(seat, "opencode", "auth.json"), []byte(`{"opencode-go":{"type":"api","key":"`+key+`"}}`), 0600); err != nil {
			t.Fatal(err)
		}
		os.Remove(filepath.Join(b.dir, "calls.txt"))
		if text, _, _, _ := answerOf(t, b.send(map[string]any{"stream": true, "session_id": "client", "messages": []map[string]any{said("user", "hi")}}).Body.String()); text != fmt.Sprint("answer ", n+1) {
			t.Fatal(text)
		}
		switched, ran := -1, -1
		for i, call := range b.calls() {
			if call == "auth switch opencode-go "+seatCredentialID(key)+" --standalone" {
				switched = i
			}
			if strings.HasPrefix(call, "run ") || (strings.HasPrefix(call, "serve ") && ran < 0) {
				ran = i
			}
			if ran >= 0 && switched < 0 {
				break
			}
		}
		if switched < 0 || ran < switched {
			t.Fatalf("%s: calls=%q", key, b.calls())
		}
	}
}

// What a new conversation opens with, and what is replayed from its history,
// keeps its pictures and files.
func TestNewSessionTakesAttachmentsAlong(t *testing.T) {
	b := newEntryBench(t, 1)
	part := func(kind, url, name string) map[string]any {
		return map[string]any{"type": kind, kind: map[string]string{"url": url, "filename": name}}
	}
	b.send(map[string]any{"stream": true, "session_id": "client", "working_dir": b.work, "messages": []map[string]any{
		{"role": "user", "content": []map[string]any{{"type": "text", "text": "keep this"}, part("file_url", "data:text/plain;base64,b2xk", "old.md")}},
		said("assistant", "kept"),
		{"role": "user", "content": []map[string]any{
			{"type": "text", "text": "compare"}, part("image_url", "data:image/png;base64,"+pixelPNG, ""), part("file_url", "data:text/plain;base64,bmV3", "new.txt")}},
	}})
	var files []string
	args := strings.Split(b.saw("args", 1), "\n")
	for i, arg := range args {
		if arg == "--file" {
			files = append(files, args[i+1])
		}
	}
	if len(files) != 3 || b.saw("stdin", 1) != "User: keep this\n\nAssistant: kept\n\nUser: compare" {
		t.Fatalf("args=%q stdin=%q", args, b.saw("stdin", 1))
	}
	for i, want := range []string{"old", "\x89PNG", "new"} {
		// Inside the working directory, where the bot's own tools may read them.
		if filepath.Dir(files[i]) != filepath.Join(b.work, ".relay_uploads", "client") {
			t.Errorf("staged at %s", files[i])
		}
		if data, err := os.ReadFile(files[i]); err != nil || !strings.HasPrefix(string(data), want) {
			t.Errorf("%s: %q %v", files[i], data, err)
		}
	}
}

// The model that answered is only in the CLI's database; a turn that failed has
// no answer to attribute.
func TestTurnReportsTheModelThatAnswered(t *testing.T) {
	needSQLite(t)
	for name, c := range map[string]struct {
		stream       bool
		event        string // after the text
		finish, want string
	}{
		"streamed":     {true, "", "stop", "opencode-go/actual"},
		"not streamed": {false, "", "stop", "opencode-go/actual"},
		"failed":       {true, `echo '{"type":"error","sessionID":"ses_new","error":{"message":"usage limit reached"}}'`, "error", ""},
	} {
		t.Run(name, func(t *testing.T) {
			b := newEntryBench(t, 1)
			db := filepath.Join(t.TempDir(), "opencode.db")
			t.Setenv("OPENCODE_DB", db)
			seedDB(t, db, `CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, data TEXT);
INSERT INTO message VALUES ('msg_1', 'ses_new', '{"role":"assistant","providerID":"opencode-go","modelID":"actual"}');`)
			script, err := os.ReadFile(filepath.Join(b.dir, "opencode"))
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(b.dir, "opencode"), append(script, c.event+"\n"...), 0700); err != nil {
				t.Fatal(err)
			}
			body := b.send(map[string]any{"stream": c.stream, "session_id": "client", "messages": []map[string]any{said("user", "hi")}}).Body.String()
			if !c.stream {
				body = "data: " + body
			}
			if _, finish, model, _ := answerOf(t, body); finish != c.finish || model != c.want {
				t.Fatalf("finish=%q model=%q\n%s", finish, model, body)
			}
		})
	}
}

// With a person's own tools mounted, what the CLI prints may quote their mail
// and documents. The driver's log is readable to whoever can log in to the node.
func TestOnlyPrivateTurnsKeepOutputFromTheLog(t *testing.T) {
	const token = "0123-one-turn-token"
	for name, c := range map[string]struct {
		env     map[string]string
		private bool
	}{
		"feishu, private": {map[string]string{"COREMAN_PLATFORM": "feishu", "COREMAN_CHAT_TYPE": "single", "COREMAN_FEISHU_PERSONAL_URL": "https://mcp.example.com", "COREMAN_FEISHU_PERSONAL_TOKEN": token}, true},
		"wecom, private":  {map[string]string{"COREMAN_PLATFORM": "wecom", "COREMAN_CHAT_TYPE": "single", "COREMAN_WECOM_PERSONAL_URL": "https://mcp.example.com", "COREMAN_WECOM_PERSONAL_TOKEN": token}, true},
		"group":           {map[string]string{"COREMAN_PLATFORM": "feishu", "COREMAN_CHAT_TYPE": "group", "COREMAN_COLLABORATION_URL": "https://mcp.example.com", "COREMAN_COLLABORATION_TOKEN": token}, false},
	} {
		t.Run(name, func(t *testing.T) {
			useGeneration(t, 1)
			t.Setenv("RELAY_DEBUG", "1") // even then
			fakeOpencode(t, `cat >/dev/null
echo 'tool failed with `+token+`: subject is quarterly plan' >&2
echo 'plain line about quarterly plan'
echo '{"broken line about quarterly plan'
echo '{"type":"text","sessionID":"ses_p","part":{"type":"text","text":"see quarterly plan"}}'
echo '{"type":"step_finish","sessionID":"ses_p","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
			withSessionState(t)
			var logged bytes.Buffer
			old := log.Writer()
			log.SetOutput(&logged)
			defer log.SetOutput(old)
			raw, _ := json.Marshal(map[string]any{"stream": true, "session_id": "client", "env_vars": c.env, "messages": []map[string]any{said("user", "about the quarterly plan")}})
			rec := httptest.NewRecorder()
			chatCompletionsHandler(rec, httptest.NewRequest("POST", "/", bytes.NewReader(raw)))
			if text, finish, _, _ := answerOf(t, rec.Body.String()); text != "see quarterly plan" || finish != "stop" {
				t.Fatal(rec.Body)
			}
			out := logged.String()
			if strings.Contains(out, token) {
				t.Errorf("token logged:\n%s", out)
			}
			if c.private && strings.Contains(out, "quarterly plan") {
				t.Errorf("private content logged:\n%s", out)
			}
			_, stderr, _ := strings.Cut(out, "opencode stderr: ")
			stderr, _, _ = strings.Cut(stderr, "\n")
			if c.private != strings.HasSuffix(stderr, "[private]") || (!c.private && stderr != "tool failed with [REDACTED]: subject is quarterly plan") {
				t.Errorf("stderr logged as %q", stderr)
			}
		})
	}
}
