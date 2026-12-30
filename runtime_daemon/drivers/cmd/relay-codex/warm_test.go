package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

const (
	// reloaded resumes the way app-server does when it takes the new config.
	reloaded = `say '{"method":"thread/status/changed","params":{"threadId":"fresh-thread","status":{"type":"notLoaded"}}}'
` + `say "{\"id\":$id,\"result\":{\"thread\":{\"id\":\"fresh-thread\"}}}"`
	leftRunning = `say '{"method":"item/started","params":{"threadId":"fresh-thread","item":{"type":"commandExecution","id":"c","command":"sleep 99","status":"inProgress"}}}'
`
	usedSubagent = `say '{"method":"item/completed","params":{"threadId":"fresh-thread","item":{"type":"collabAgentToolCall","id":"s","tool":"spawnAgent","status":"completed"}}}'
`
	subagentSpoke = `say '{"method":"item/completed","params":{"threadId":"child","item":{"type":"agentMessage","id":"x","text":"hi"}}}'
`
)

type warmBench struct {
	t           *testing.T
	log         string
	home, dir   string
	freeMemory  int64
	groupMemory int64
}

// newWarmBench keeps processes for an hour around a fake codex.
func newWarmBench(t *testing.T, resume, turn string) *warmBench {
	t.Helper()
	b := &warmBench{t: t, log: filepath.Join(t.TempDir(), "app.log"), home: t.TempDir(), freeMemory: 64 << 30, groupMemory: 1 << 20}
	t.Setenv("APPLOG", b.log)
	t.Setenv("CODEX_HOME", b.home)
	day := filepath.Join(b.home, "sessions", "2026", "01", "02")
	if err := os.MkdirAll(day, 0700); err != nil {
		t.Fatal(err)
	}
	b.write(filepath.Join(day, "rollout-x-fresh-thread.jsonl"), "{}\n")
	b.write(filepath.Join(b.home, "auth.json"), "{}")
	withSessionState(t)
	b.dir = fakeCodex(t, appServerStub(resume, turn))
	oldGroups, oldFree, oldTrim := groupMemory, availableMemory, trimAfterTurn
	trimAfterTurn = trimWarm
	groupMemory = func() map[int]int64 {
		groups := map[int]int64{}
		for _, w := range kept() {
			groups[w.proc.cmd.Process.Pid] = b.groupMemory
		}
		return groups
	}
	availableMemory = func() (int64, bool) { return b.freeMemory, true }
	warmMu.Lock()
	warmIdle = time.Hour
	warmMu.Unlock()
	t.Cleanup(func() {
		processes := kept()
		stopKeeping()
		for _, w := range processes {
			<-w.proc.reaped
		}
		groupMemory, availableMemory, trimAfterTurn = oldGroups, oldFree, oldTrim
	})
	return b
}

func kept() []*warmProc {
	warmMu.Lock()
	defer warmMu.Unlock()
	return append([]*warmProc(nil), warmProcs...)
}

func (b *warmBench) write(path, text string) {
	b.t.Helper()
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		b.t.Fatal(err)
	}
}

func personRequest(session, person, token string) *openai.ChatCompletionRequest {
	req := appRequest(session)
	req.EnvVars = map[string]string{
		"COREMAN_PLATFORM": "feishu", "COREMAN_PLATFORM_USER_ID": person, "BOT_TOKEN_DEMO": token,
		"COREMAN_COLLABORATION_URL": "https://mcp.example.com/c", "COREMAN_COLLABORATION_TOKEN": token,
	}
	return req
}

func (b *warmBench) turn(req *openai.ChatCompletionRequest, model string) string {
	b.t.Helper()
	req.WorkingDir = b.dir
	input := buildCodexInput(req, model, threads.Get(req.SessionID), "")
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, "m", true, b.dir, req.EnvVars, req.SessionID, nil)
	return rec.Body.String()
}

// processes splits what the fake codex saw by process.
func (b *warmBench) processes() []string {
	data, _ := os.ReadFile(b.log)
	return strings.Split(string(data), "ARGS ")[1:]
}

func TestKeptProcessServesTheNextTurnWithItsOwnCredentials(t *testing.T) {
	b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
	for _, token := range []string{"FIRST", "SECOND", "THIRD"} {
		if body := b.turn(personRequest("s", "ann", token), "m"); !strings.Contains(body, `"content":"ok"`) || !strings.Contains(body, `"finish_reason":"stop"`) {
			t.Fatal(body)
		}
	}
	processes := b.processes()
	if len(processes) != 1 || len(kept()) != 1 {
		t.Fatalf("%d processes, %d kept", len(processes), len(kept()))
	}
	start, requests, _ := strings.Cut(processes[0], "\n")
	if start != "app-server ENV " {
		t.Errorf("a turn's variables reached the process: %s", start)
	}
	resumes := 0
	for _, line := range strings.Split(requests, "\n") {
		if !strings.Contains(line, `"method":"thread/resume"`) {
			continue
		}
		resumes++
		var request struct {
			Params struct {
				Config map[string]json.RawMessage `json:"config"`
			} `json:"params"`
		}
		if err := json.Unmarshal([]byte(line), &request); err != nil {
			t.Fatal(err)
		}
		want := []string{"", "SECOND", "THIRD"}[resumes]
		if got := string(request.Params.Config["mcp_servers.coreman_collaboration"]); !strings.Contains(got, `"Authorization":"Bearer `+want+`"`) {
			t.Errorf("MCP: %s", got)
		}
		if got := string(request.Params.Config["shell_environment_policy.set"]); !strings.Contains(got, `"BOT_TOKEN_DEMO":"`+want+`"`) {
			t.Errorf("commands: %s", got)
		}
		if strings.Contains(line, "FIRST") {
			t.Errorf("an old credential came back: %s", line)
		}
	}
	if resumes != 2 || strings.Count(requests, `"method":"thread/unsubscribe"`) != 3 {
		t.Fatal(requests)
	}
}

// app-server answers a resume the same whether or not it took the new config.
func TestResumeThatKeptTheOldConfigIsNotUsed(t *testing.T) {
	b := newWarmBench(t, resumeAs("fresh-thread"), answerOn("fresh-thread", "ok"))
	b.turn(personRequest("s", "ann", "FIRST"), "m")
	if body := b.turn(personRequest("s", "ann", "SECOND"), "m"); strings.Count(body, `"content":"ok"`) != 1 || !strings.Contains(body, `"finish_reason":"stop"`) {
		t.Fatal(body)
	}
	processes := b.processes()
	if len(processes) != 2 || strings.Count(processes[0], `"method":"turn/start"`) != 1 {
		t.Fatalf("the turn ran on the old process:\n%s", strings.Join(processes, "\n---\n"))
	}
}

func TestKeptProcessIsClosedForAnyOtherTurn(t *testing.T) {
	plain := func(*warmBench, *openai.ChatCompletionRequest) {}
	cases := map[string]struct {
		model  string
		change func(b *warmBench, req *openai.ChatCompletionRequest)
	}{
		"another person": {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) {
			req.EnvVars["COREMAN_PLATFORM_USER_ID"] = "bob"
		}},
		"another login": {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) { req.EnvVars["COREMAN_USER_LOGIN"] = "ann2" }},
		"another model": {"m2", plain},
		"a new credential": {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) {
			req.EnvVars["BOT_TOKEN_OTHER"] = "x"
		}},
		"a tool taken away": {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) {
			delete(req.EnvVars, "COREMAN_COLLABORATION_URL")
			req.EnvVars["COREMAN_COLLABORATION_UR"] = ""
		}},
		"other permissions": {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) { req.PermissionMode = "read-only" }},
		"a new thread":      {"m", func(_ *warmBench, req *openai.ChatCompletionRequest) { threads.Forget(req.SessionID) }},
		"a changed thread": {"m", func(b *warmBench, _ *openai.ChatCompletionRequest) {
			b.write(rolloutPath("fresh-thread"), "{}\n{}\n")
		}},
		"another login of codex": {"m", func(b *warmBench, _ *openai.ChatCompletionRequest) {
			b.write(filepath.Join(b.home, "auth.json"), `{"new":1}`)
		}},
		"another codex": {"m", func(b *warmBench, _ *openai.ChatCompletionRequest) {
			b.write(filepath.Join(b.dir, "codex"), "#!/bin/sh\n# new\n"+appServerStub(reloaded, answerOn("fresh-thread", "ok")))
		}},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
			b.turn(personRequest("s", "ann", "FIRST"), "m")
			first := kept()
			if len(first) != 1 {
				t.Fatal("not kept")
			}
			req := personRequest("s", "ann", "SECOND")
			c.change(b, req)
			if body := b.turn(req, c.model); !strings.Contains(body, `"content":"ok"`) {
				t.Fatal(body)
			}
			select {
			case <-first[0].proc.reaped:
			default:
				t.Error("the kept process is still there")
			}
			if n := len(b.processes()); n != 2 {
				t.Errorf("%d processes", n)
			}
		})
	}
}

func TestProcessIsNotKeptAfter(t *testing.T) {
	done := answerOn("fresh-thread", "ok")
	cases := map[string]struct {
		turn   string
		change func(req *openai.ChatCompletionRequest)
	}{
		"a command still running":       {turnBegun + leftRunning + done, nil},
		"work with a subagent":          {turnBegun + usedSubagent + done, nil},
		"a subagent of an earlier turn": {turnBegun + subagentSpoke + done, nil},
		"a failed turn":                 {turnBegun + `say '{"method":"turn/completed","params":{"threadId":"fresh-thread","turn":{"id":"u1","status":"failed","error":{"message":"no"}}}}'`, nil},
		"an unknown person": {done, func(req *openai.ChatCompletionRequest) {
			delete(req.EnvVars, "COREMAN_PLATFORM_USER_ID")
		}},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			b := newWarmBench(t, reloaded, c.turn)
			req := personRequest("s", "ann", "FIRST")
			if c.change != nil {
				c.change(req)
			}
			b.turn(req, "m")
			if len(b.processes()) != 1 || len(kept()) != 0 {
				t.Fatal("kept")
			}
		})
	}
	t.Run("a background terminal", func(t *testing.T) {
		b := newWarmBench(t, reloaded, done)
		t.Setenv("TERMINALS", `{\"processId\":\"1\"}`)
		b.turn(personRequest("s", "ann", "FIRST"), "m")
		if len(kept()) != 0 {
			t.Fatal("kept")
		}
	})
	t.Run("the switch is off", func(t *testing.T) {
		b := newWarmBench(t, reloaded, done)
		warmMu.Lock()
		warmIdle = 0
		warmMu.Unlock()
		b.turn(personRequest("s", "ann", "FIRST"), "m")
		if len(kept()) != 0 {
			t.Fatal("kept")
		}
	})
	t.Run("a stopped turn", func(t *testing.T) {
		b := newWarmBench(t, reloaded, turnBegun)
		ctx, cancel := context.WithCancel(context.Background())
		over := make(chan struct{})
		req := personRequest("s", "ann", "FIRST")
		go func() {
			handleStreamResponse(httptest.NewRecorder(), httptest.NewRequest("POST", "/", nil).WithContext(ctx), buildCodexInput(req, "m", "", ""), "r", 1, "m", false, b.dir, req.EnvVars, "s", nil)
			close(over)
		}()
		waitTurn(t, "s")
		cancel()
		<-over
		if len(kept()) != 0 {
			t.Fatal("kept")
		}
	})
}

func (b *warmBench) fill(n int) []*warmProc {
	b.t.Helper()
	for i := range n {
		b.turn(personRequest(fmt.Sprint("s", i), "ann", "T"), "m")
	}
	return kept()
}

func sessionsKept() string {
	var names []string
	for _, w := range kept() {
		names = append(names, w.session)
	}
	return strings.Join(names, " ")
}

func TestWarmLimits(t *testing.T) {
	ok := answerOn("fresh-thread", "ok")
	t.Run("ten at most, the longest unused goes first", func(t *testing.T) {
		b := newWarmBench(t, reloaded, ok)
		b.fill(10)
		b.turn(personRequest("s0", "ann", "T"), "m") // used again
		b.turn(personRequest("s10", "ann", "T"), "m")
		trimWarm()
		if got := sessionsKept(); got != "s2 s3 s4 s5 s6 s7 s8 s9 s0 s10" {
			t.Fatal(got)
		}
	})
	t.Run("thirty minutes", func(t *testing.T) {
		b := newWarmBench(t, reloaded, ok)
		all := b.fill(2)
		warmMu.Lock()
		all[0].lastUsed = time.Now().Add(-2 * time.Hour)
		warmMu.Unlock()
		trimWarm()
		<-all[0].proc.reaped
		if got := sessionsKept(); got != "s1" {
			t.Fatal(got)
		}
	})
	t.Run("memory of one process", func(t *testing.T) {
		b := newWarmBench(t, reloaded, ok)
		b.fill(1)
		b.groupMemory = maxWarmRSS + 1
		trimWarm()
		if len(kept()) != 0 {
			t.Fatal("kept")
		}
	})
	t.Run("memory of the node", func(t *testing.T) {
		b := newWarmBench(t, reloaded, ok)
		b.fill(3)
		calls := 0
		availableMemory = func() (int64, bool) { calls++; return int64(calls) * (minFreeMemory/2 + 1), true }
		trimWarm()
		if got := sessionsKept(); got != "s1 s2" {
			t.Fatal(got)
		}
	})
	t.Run("forty turns", func(t *testing.T) {
		b := newWarmBench(t, reloaded, ok)
		b.fill(1)[0].proc.turns = maxWarmTurns - 1
		b.fill(1)
		if len(kept()) != 0 || len(b.processes()) != 1 {
			t.Fatal("kept past the limit")
		}
	})
}

func TestStopKeepingClosesEveryProcess(t *testing.T) {
	b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
	all := b.fill(2)
	stopKeeping()
	for _, w := range all {
		<-w.proc.reaped
	}
	if len(b.fill(1)) != 0 {
		t.Fatal("kept by a retired driver")
	}
}

// The driver's shutdown must not wait for processes nobody is using.
func TestShutdownClosesKeptProcess(t *testing.T) {
	b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
	w := b.fill(1)[0]
	w.proc.interrupt() // what proc.Shutdown calls
	select {
	case <-w.proc.reaped:
	case <-time.After(3 * time.Second):
		t.Fatal("still running")
	}
	if body := b.turn(personRequest("s0", "ann", "T"), "m"); !strings.Contains(body, `"content":"ok"`) {
		t.Fatal("a dead kept process must not cost the next turn: " + body)
	}
}

func TestCompactionFreesTheThread(t *testing.T) {
	b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
	w := b.fill(1)[0]
	b.write(rolloutPath("fresh-thread"), `{"payload":{"type":"token_count","info":{"last_token_usage":{"total_tokens":90},"model_context_window":100}}}`+"\n")
	old := runCompaction
	defer func() { runCompaction = old }()
	freed := false
	runCompaction = func(context.Context, string, string, string, string, string) error {
		select {
		case <-w.proc.reaped:
			freed = true
		default:
		}
		return nil
	}
	job := ensureCompaction("fresh-thread", b.dir, "m", "", 0)
	if job == nil {
		t.Fatal("no compaction")
	}
	<-job.done
	if !freed {
		t.Fatal("the kept process still held the thread")
	}
}

func TestThreadConfigResolvesProjectMCP(t *testing.T) {
	dir := writeProjectMCP(t, `{"mcpServers":{
		"local":{"command":"npx","args":["-y","x"],"env":{"KEY":"${KEY}","MODE":"read","UNSET_VAR":"${UNSET_VAR}"}},
		"remote":{"type":"http","url":"https://mcp.example.com/mcp","headers":{"Authorization":"Bearer ${KEY}","X-Team":"${UNSET_VAR}","X-Client":"coreman"}}
	}}`)
	req := &openai.ChatCompletionRequest{WorkingDir: dir, AddDirs: []string{"/w"}, EnvVars: map[string]string{
		"KEY": "k1", "COREMAN_PLATFORM_USER_ID": "ann", "COREMAN_FEISHU_PERSONAL_TOKEN": "not-mounted"}}
	app := buildCodexInput(req, "m", "", "").App
	raw, _ := json.Marshal(app.Config)
	for _, want := range []string{
		`"mcp_servers.skill_local":{"args":["-y","x"],"command":"npx","cwd":` + tomlString(dir) + `,"env":{"KEY":"k1","MODE":"read"}}`,
		`"mcp_servers.skill_remote":{"http_headers":{"Authorization":"Bearer k1","X-Client":"coreman"},"url":"https://mcp.example.com/mcp"}`,
		`"mcp_servers.coreman_collaboration":{"enabled":false,"url":"http://127.0.0.1:1/disabled"}`,
		`"sandbox_workspace_write.writable_roots":["/w"]`,
	} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("missing %s in\n%s", want, raw)
		}
	}
	if strings.Contains(string(raw), "not-mounted") {
		t.Error("a credential without its server was passed on")
	}
	req.EnvVars["KEY"] = "k2"
	if again := buildCodexInput(req, "m", "", "").App; again.Scope != app.Scope || app.Scope == "" {
		t.Error("a new value of the same credential is the same scope")
	}
}

func TestMemoryReadings(t *testing.T) {
	if free, ok := systemAvailable(); !ok || free < 1<<20 {
		t.Errorf("available = %d %v", free, ok)
	}
	if groups := groupRSS(); len(groups) == 0 {
		t.Error("no process groups")
	}
}
