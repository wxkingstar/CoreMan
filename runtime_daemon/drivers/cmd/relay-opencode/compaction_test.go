package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

func clearOpencodeCompactionState(ids ...string) {
	compactMu.Lock()
	for _, id := range ids {
		delete(compactFails, id)
		delete(compactJobs, id)
	}
	compactMu.Unlock()
	sessionContextTokens.Lock()
	for _, id := range ids {
		delete(sessionContextTokens.m, id)
	}
	sessionContextTokens.Unlock()
}

// TestDetachedCompactionSurvivesClientDisconnect verifies that cancelling the
// waiting request context (e.g. a superseding message) stops waiting without
// interrupting the background compaction, and the next turn joins the same job.
func TestDetachedCompactionSurvivesClientDisconnect(t *testing.T) {
	useGeneration(t, 2)
	clearOpencodeCompactionState("ses_detach")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_detach") })
	setSessionContextTokens("ses_detach", 500_000)

	started := make(chan struct{})
	release := make(chan struct{})
	var calls atomic.Int32
	var bgCtxCanceled atomic.Bool
	prev := runCompaction
	runCompaction = func(ctx context.Context, sessionID, _, _ string, _ []string) error {
		calls.Add(1)
		close(started)
		<-release
		if ctx.Err() != nil {
			bgCtxCanceled.Store(true)
			return ctx.Err()
		}
		return nil
	}
	t.Cleanup(func() { runCompaction = prev })

	in := opencodeInput{
		IsResume:         true,
		Session:          "ses_detach",
		SessionID:        "client-1",
		MaxContextTokens: 400_000,
		Args:             []string{"run", "--session", "ses_detach"},
	}
	job1 := ensureCompaction(in, t.TempDir(), nil)
	if job1 == nil {
		t.Fatal("expected compaction job to start")
	}
	<-started

	// First request is cancelled while waiting.
	reqCtx1, cancel1 := context.WithCancel(context.Background())
	cancel1()
	if awaitCompaction(reqCtx1, job1, nil) {
		t.Fatal("awaitCompaction should return false when caller context is cancelled")
	}

	// Second request arrives while compaction is still running: must join job1.
	job2 := ensureCompaction(in, t.TempDir(), nil)
	if job2 != job1 {
		t.Fatalf("second turn must join the running compaction job")
	}
	if calls.Load() != 1 {
		t.Fatalf("runCompaction called %d times, want 1", calls.Load())
	}

	close(release)
	if !awaitCompaction(context.Background(), job2, nil) {
		t.Fatal("second turn should wait for detached compaction to complete")
	}
	if bgCtxCanceled.Load() {
		t.Fatal("detached compaction context must not be cancelled when caller leaves")
	}
	if got := sessionContextUsed("ses_detach"); got != 0 {
		t.Fatalf("sessionContextUsed after detached compaction = %d, want 0", got)
	}
}

func TestBuildInputMaxContextTokens(t *testing.T) {
	for _, tc := range []struct {
		name string
		raw  *int
		want int
	}{
		{"omitted", nil, 0},
		{"zero", intPtr(0), 0},
		{"negative", intPtr(-5), 0},
		{"positive", intPtr(131072), 131072},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := &openai.ChatCompletionRequest{MaxContextTokens: tc.raw}
			if got := buildInput(req, "m", "ses_a", "", "").MaxContextTokens; got != tc.want {
				t.Fatalf("MaxContextTokens = %d, want %d", got, tc.want)
			}
		})
	}
}

func intPtr(v int) *int { return &v }

func TestParseCompactionContext(t *testing.T) {
	cases := []struct {
		raw        string
		wantStatus string
		wantTokens int
	}{
		{`{"data":{"messages":[{"type":"compaction","status":"completed","post_tokens":777}]}}`, "completed", 777},
		{`{"data":{"messages":[{"role":"compaction","status":"failed"}]}}`, "failed", 0},
		{`{"data":{"message":{"part":{"type":"compaction","status":"running"}}}}`, "running", 0},
		{`{"data":{"compaction":{"status":"completed","usage":{"input":100,"cache":{"read":900}}}}}`, "completed", 1000},
		{`{"data":{"messages":[]}}`, "", 0},
	}
	for _, tc := range cases {
		status, tokens := parseCompactionContext([]byte(tc.raw))
		if status != tc.wantStatus || tokens != tc.wantTokens {
			t.Errorf("parse(%s) = %q/%d, want %q/%d", tc.raw, status, tokens, tc.wantStatus, tc.wantTokens)
		}
	}
}

func TestMaybeCompactSessionSkippedWhenUnsetZeroOr1x(t *testing.T) {
	var hits atomic.Int32
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		http.NotFound(w, r)
	}))
	defer ts.Close()
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	resume := opencodeInput{IsResume: true, Session: "ses_a", Args: []string{"run", "--session", "ses_a"}}

	t.Run("1.x is a no-op", func(t *testing.T) {
		clearOpencodeCompactionState("ses_a")
		t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
		useGeneration(t, 1)
		setSessionContextTokens("ses_a", 5000)
		in := resume
		in.MaxContextTokens = 1000
		if err := maybeCompactSession(context.Background(), srv, in, nil, nil); err != nil {
			t.Fatal(err)
		}
		if hits.Load() != 0 {
			t.Fatalf("1.x made %d server request(s)", hits.Load())
		}
		if got := sessionContextUsed("ses_a"); got != 5000 {
			t.Fatalf("context tokens changed: %d", got)
		}
	})

	t.Run("unset or zero limit", func(t *testing.T) {
		useGeneration(t, 2)
		clearOpencodeCompactionState("ses_a")
		t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
		setSessionContextTokens("ses_a", 5000)
		for _, max := range []int{0, 1000} {
			in := resume
			in.MaxContextTokens = max
			if max == 1000 {
				setSessionContextTokens("ses_a", 500) // below the threshold
			}
			if err := maybeCompactSession(context.Background(), srv, in, nil, nil); err != nil {
				t.Fatal(err)
			}
		}
		if hits.Load() != 0 {
			t.Fatalf("made %d server request(s)", hits.Load())
		}
	})
}

// TestSecondCompactionWaitsForNewCompletion verifies that an older completed
// compaction in /context is not mistaken for the new run, including on the
// first poll where the new message has not appeared yet.
func TestSecondCompactionWaitsForNewCompletion(t *testing.T) {
	type fakeMsg struct {
		ID, Status string
		Polls      int
	}
	var mu sync.Mutex
	msgs := []*fakeMsg{{ID: "msg_old", Status: "completed"}}
	var pending *fakeMsg
	pollsSincePost := 0
	posts := 0
	var gotPath, gotBody string
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			raw, _ := io.ReadAll(r.Body)
			mu.Lock()
			posts++
			gotPath, gotBody = r.URL.Path, strings.TrimSpace(string(raw))
			pending = &fakeMsg{ID: fmt.Sprintf("msg_new_%d", posts), Status: "running"}
			pollsSincePost = 0
			id := pending.ID
			mu.Unlock()
			fmt.Fprintf(w, `{"data":{"id":%q,"status":"running"}}`, id)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			time.Sleep(15 * time.Millisecond) // slow poll: keepalive must still fire
			mu.Lock()
			if pending != nil {
				pollsSincePost++
				if pollsSincePost >= 2 { // first poll still shows only the old message
					msgs = append(msgs, pending)
					pending = nil
				}
			}
			out := make([]map[string]any, 0, len(msgs))
			for _, m := range msgs {
				if m.Status == "running" {
					m.Polls++
					if m.Polls >= 3 {
						m.Status = "completed"
					}
				}
				entry := map[string]any{"id": m.ID, "type": "compaction", "status": m.Status}
				if m.Status == "completed" {
					// Tokens fed into the summarizer: the pre-compaction size.
					entry["tokens"] = map[string]any{"input": 5000, "cache": map[string]any{"read": 0}}
				}
				out = append(out, entry)
			}
			mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"messages": out}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })

	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	useGeneration(t, 2)
	setSessionContextTokens("ses_a", 5000)

	var notices, keepalives atomic.Int32
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	in := opencodeInput{
		IsResume: true, Session: "ses_a", SessionID: "client",
		Args: []string{"run", "--standalone", "--session", "ses_a"}, MaxContextTokens: 1000,
	}
	if err := maybeCompactSession(context.Background(), srv, in,
		func() { notices.Add(1) },
		func() { keepalives.Add(1) }); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if posts != 1 || gotPath != "/api/session/ses_a/compact" || gotBody != "{}" {
		t.Fatalf("compact request: posts=%d path=%q body=%q", posts, gotPath, gotBody)
	}
	if len(msgs) != 2 || msgs[0].ID != "msg_old" {
		t.Fatalf("compaction messages = %+v", msgs)
	}
	newMsg := msgs[1]
	if newMsg.ID != "msg_new_1" || newMsg.Status != "completed" || newMsg.Polls < 3 {
		t.Fatalf("new compaction not awaited: %+v", *newMsg)
	}
	if notices.Load() != 1 {
		t.Fatalf("notices = %d", notices.Load())
	}
	if keepalives.Load() == 0 {
		t.Fatal("no keepalive while waiting for compaction")
	}
	if got := sessionContextUsed("ses_a"); got != 0 {
		t.Fatalf("context tokens after compaction = %d, want 0 (reported tokens are pre-compaction)", got)
	}
	compactMu.Lock()
	_, failed := compactFails["ses_a"]
	compactMu.Unlock()
	if failed {
		t.Fatal("a successful compaction must not leave a cooldown")
	}
}

// TestSecondCompactionWithoutPOSTIDUsesSnapshot covers servers whose compact
// response carries no id: the pre-POST snapshot of existing compaction
// messages still keeps an older completed message from matching.
func TestSecondCompactionWithoutPOSTIDUsesSnapshot(t *testing.T) {
	type fakeMsg struct {
		ID, Status string
		Polls      int
	}
	var mu sync.Mutex
	msgs := []*fakeMsg{{ID: "msg_old", Status: "completed"}}
	var pending *fakeMsg
	pollsSincePost := 0
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			mu.Lock()
			pending = &fakeMsg{ID: "msg_new", Status: "running"}
			pollsSincePost = 0
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"status":"running"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			mu.Lock()
			if pending != nil {
				pollsSincePost++
				if pollsSincePost >= 2 {
					msgs = append(msgs, pending)
					pending = nil
				}
			}
			out := make([]map[string]any, 0, len(msgs))
			for _, m := range msgs {
				if m.Status == "running" {
					m.Polls++
					if m.Polls >= 2 {
						m.Status = "completed"
					}
				}
				out = append(out, map[string]any{"id": m.ID, "type": "compaction", "status": m.Status})
			}
			mu.Unlock()
			json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"messages": out}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })

	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	useGeneration(t, 2)
	setSessionContextTokens("ses_a", 5000)
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	in := opencodeInput{
		IsResume: true, Session: "ses_a", SessionID: "client",
		Args: []string{"run", "--standalone", "--session", "ses_a"}, MaxContextTokens: 1000,
	}
	if err := maybeCompactSession(context.Background(), srv, in, nil, nil); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(msgs) != 2 || msgs[1].ID != "msg_new" || msgs[1].Status != "completed" || msgs[1].Polls < 2 {
		t.Fatalf("new compaction not awaited by snapshot: %+v", msgs)
	}
	if got := sessionContextUsed("ses_a"); got != 0 {
		t.Fatalf("context tokens after compaction = %d, want 0", got)
	}
}

// TestCompletedCompactionPreTokensResetAndNoLoop verifies that a completed
// compaction reporting pre-compaction tokens (>= max_context_tokens) resets the
// observed context to 0 and does not re-trigger on the next turn.
func TestCompletedCompactionPreTokensResetAndNoLoop(t *testing.T) {
	var mu sync.Mutex
	started := false
	messages := []string{}
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			started = true
			messages = append(messages, "msg_1")
			fmt.Fprint(w, `{"data":{"id":"msg_1"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			out := make([]map[string]any, 0, len(messages))
			if started {
				out = append(out, map[string]any{
					"id": "msg_1", "type": "compaction", "status": "completed",
					"tokens": map[string]any{"input": 6000, "cache": map[string]any{"read": 1000}},
				})
			}
			json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"messages": out}})
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })

	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	useGeneration(t, 2)
	setSessionContextTokens("ses_a", 7000)

	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	in := opencodeInput{
		IsResume: true, Session: "ses_a", SessionID: "client",
		Args: []string{"run", "--standalone", "--session", "ses_a"}, MaxContextTokens: 1000,
	}
	if err := maybeCompactSession(context.Background(), srv, in, nil, nil); err != nil {
		t.Fatal(err)
	}
	if got := sessionContextUsed("ses_a"); got != 0 {
		t.Fatalf("context tokens after compaction = %d, want 0", got)
	}
	if compactionDue("ses_a", 1000) {
		t.Fatal("pre-compaction token report must not leave the session due")
	}
	// The next turn must not compact again before its first step_finish.
	if err := maybeCompactSession(context.Background(), srv, in, nil, nil); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if !started || len(messages) != 1 {
		t.Fatalf("compacted again: messages=%v", messages)
	}
}

func runBoundTurn(t *testing.T, clientSession string, maxContextTokens int, stream bool) string {
	t.Helper()
	req := &openai.ChatCompletionRequest{
		Model:            "opencode/opencode-go/m",
		Stream:           stream,
		SessionID:        clientSession,
		MaxContextTokens: &maxContextTokens,
		Messages:         []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	}
	input, _ := turnInput(req, req.Model, bindings.Get(clientSession), "", "")
	rec := httptest.NewRecorder()
	if stream {
		handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, req.Model, false, "", nil, clientSession, nil)
	} else {
		handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), input, "r", 1, req.Model, "", nil, clientSession, nil)
	}
	return rec.Body.String()
}

func waitFileContains(t *testing.T, path, want string, count int) string {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		raw, _ := os.ReadFile(path)
		if strings.Count(string(raw), want) >= count {
			return string(raw)
		}
	}
	raw, _ := os.ReadFile(path)
	t.Fatalf("%s never contained %q %d time(s):\n%s", path, want, count, raw)
	return ""
}

func TestHandlerCompacts2xBeforeTurn(t *testing.T) {
	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })

	dir := fakeServe(t, "compact")
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	if err := bindings.Set("client", "ses_a"); err != nil {
		t.Fatal(err)
	}
	setSessionContextTokens("ses_a", 5000)

	body := runBoundTurn(t, "client", 1000, true)
	notice, answer := strings.Index(body, "正在压缩上下文"), strings.Index(body, "compacted answer")
	if notice < 0 || answer < notice {
		t.Fatalf("want the compaction notice before the answer:\n%s", body)
	}
	notes := serverNotes(t, dir)
	compactAt := strings.Index(notes, "compact ses_a {}")
	runAt := strings.Index(notes, "run-start")
	afterCompact := ""
	if compactAt >= 0 {
		afterCompact = notes[compactAt:]
	}
	runningRel := strings.Index(afterCompact, "context ses_a running")
	completedRel := strings.Index(afterCompact, "context ses_a completed")
	if compactAt < 0 || runAt < 0 || runningRel < 0 || completedRel < runningRel || runAt < compactAt+completedRel {
		t.Fatalf("compaction did not finish before the prompt:\n%s", notes)
	}
	if got := sessionContextUsed("ses_a"); got != 100 {
		t.Fatalf("context tokens after the turn = %d, want the step's 100", got)
	}
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	if string(calls) != "serve --stdio\nserve --stdio\nrun --server\n" {
		t.Fatalf("calls=%q", calls)
	}
}

func TestHandlerFailedCompactionCooldown(t *testing.T) {
	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })

	dir := fakeServe(t, "compact-fail")
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	if err := bindings.Set("client", "ses_a"); err != nil {
		t.Fatal(err)
	}
	setSessionContextTokens("ses_a", 5000)

	body := runBoundTurn(t, "client", 1000, true)
	if !strings.Contains(body, "answer after failed compaction") {
		t.Fatalf("failed compaction must not fail the turn:\n%s", body)
	}
	// The turn's step reports a full context again, so the next request would
	// compact unless the failure cooldown holds.
	if got := sessionContextUsed("ses_a"); got < 1000 {
		t.Fatalf("context after turn = %d", got)
	}
	notesPath := filepath.Join(dir, "server.txt")
	notes := waitFileContains(t, notesPath, "compact ses_a", 1)
	if strings.Count(notes, "compact ses_a") != 1 {
		t.Fatalf("compact attempts = %d:\n%s", strings.Count(notes, "compact ses_a"), notes)
	}
	compactMu.Lock()
	_, failed := compactFails["ses_a"]
	compactMu.Unlock()
	if !failed {
		t.Fatal("failed compaction must record a cooldown")
	}
	if compactionDue("ses_a", 1000) {
		t.Fatal("cooldown must suppress compaction")
	}

	if body := runBoundTurn(t, "client", 1000, true); !strings.Contains(body, "answer after failed compaction") {
		t.Fatalf("second turn failed:\n%s", body)
	}
	raw, _ := os.ReadFile(notesPath)
	if strings.Count(string(raw), "compact ses_a") != 1 {
		t.Fatalf("cooldown did not hold:\n%s", raw)
	}

	// Just before 30 minutes the cooldown still holds; after it, a new attempt
	// is allowed and the turn proceeds even though it fails again.
	compactMu.Lock()
	compactFails["ses_a"] = time.Now().Add(-compactRetryAfter + time.Minute)
	compactMu.Unlock()
	if compactionDue("ses_a", 1000) {
		t.Fatal("cooldown ended early")
	}
	compactMu.Lock()
	compactFails["ses_a"] = time.Now().Add(-compactRetryAfter - time.Second)
	compactMu.Unlock()
	if !compactionDue("ses_a", 1000) {
		t.Fatal("cooldown must end after compactRetryAfter")
	}
	if body := runBoundTurn(t, "client", 1000, true); !strings.Contains(body, "answer after failed compaction") {
		t.Fatalf("third turn failed:\n%s", body)
	}
	raw, _ = os.ReadFile(notesPath)
	if got := strings.Count(string(raw), "compact ses_a"); got != 2 {
		t.Fatalf("compact attempts after cooldown = %d:\n%s", got, raw)
	}
}
