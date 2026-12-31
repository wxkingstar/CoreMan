package main

import (
	"context"
	"encoding/json"
	"errors"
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

func useQuickPolling(t *testing.T) {
	t.Helper()
	oldPoll, oldKeep := compactPollInterval, compactKeepalive
	compactPollInterval, compactKeepalive = 5*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { compactPollInterval, compactKeepalive = oldPoll, oldKeep })
}

func resumeInput(opencodeSession, clientSession string, maxContext int) opencodeInput {
	return opencodeInput{
		IsResume:         true,
		Session:          opencodeSession,
		SessionID:        clientSession,
		MaxContextTokens: maxContext,
		Args:             []string{"run", "--standalone", "--session", opencodeSession},
	}
}

func stubCompaction(t *testing.T, fn func(ctx context.Context, sessionID, uploads, workingDir string, env []string, input opencodeInput) error) {
	t.Helper()
	prev := runCompaction
	runCompaction = fn
	t.Cleanup(func() { runCompaction = prev })
}

// TestDetachedCompactionSurvivesClientDisconnect verifies that cancelling the
// waiting request context (e.g. a superseding message) stops waiting without
// interrupting the background compaction, and the next turn joins the same job.
func TestDetachedCompactionSurvivesClientDisconnect(t *testing.T) {
	useGeneration(t, 2)
	withSessionState(t)
	clearOpencodeCompactionState("ses_detach")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_detach") })
	setSessionContextTokensFor("ses_detach", "client-1", 500_000)

	started := make(chan struct{})
	release := make(chan struct{})
	var calls atomic.Int32
	var bgCtxCanceled atomic.Bool
	stubCompaction(t, func(ctx context.Context, sessionID, _, _ string, _ []string, _ opencodeInput) error {
		calls.Add(1)
		close(started)
		<-release
		if ctx.Err() != nil {
			bgCtxCanceled.Store(true)
			return ctx.Err()
		}
		return nil
	})

	in := resumeInput("ses_detach", "client-1", 400_000)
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
	if got := sessionContextUsed("ses_detach", "client-1"); got != 0 {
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

// TestColdCacheWriteCountsTowardContextTokens verifies a step that wrote its
// prompt into the cache (input small, cache.write large) still counts as a
// full context and triggers compaction on the next turn.
func TestColdCacheWriteCountsTowardContextTokens(t *testing.T) {
	useGeneration(t, 2)
	withSessionState(t)
	clearOpencodeCompactionState("ses_cold")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_cold") })

	part := &opencodePart{Tokens: &opencodeTokens{Input: 100}}
	part.Tokens.Cache.Read = 0
	part.Tokens.Cache.Write = 200_000
	noteStepContextTokensFor("client-cold", "ses_cold", part)

	if got := sessionContextUsed("ses_cold", "client-cold"); got != 200_100 {
		t.Fatalf("context tokens = %d, want 200100", got)
	}

	var calls atomic.Int32
	stubCompaction(t, func(ctx context.Context, sessionID, uploads, workingDir string, env []string, input opencodeInput) error {
		calls.Add(1)
		return nil
	})
	in := resumeInput("ses_cold", "client-cold", 150_000)
	job := ensureCompaction(in, t.TempDir(), nil)
	if job == nil {
		t.Fatal("cold-cache write must count toward max_context_tokens and trigger compaction")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("compaction did not finish")
	}
	if calls.Load() != 1 {
		t.Fatalf("runCompaction called %d times, want 1", calls.Load())
	}
}

func TestCollectCompactionMessages(t *testing.T) {
	cases := []struct {
		raw        string
		wantStatus string
		wantTokens int
	}{
		{`{"data":{"messages":[{"type":"compaction","status":"completed","post_tokens":777}]}}`, "completed", 777},
		{`{"data":{"messages":[{"role":"compaction","status":"failed"}]}}`, "failed", 0},
		{`{"data":{"message":{"part":{"type":"compaction","status":"running"}}}}`, "running", 0},
		{`{"data":{"compaction":{"status":"completed","usage":{"input":100,"cache":{"read":900}}}}}`, "completed", 1000},
		{`{"data":{"compaction":{"status":"completed","usage":{"input":100,"cache":{"write":2000}}}}}`, "completed", 2100},
		{`{"data":{"messages":[]}}`, "", 0},
	}
	for _, tc := range cases {
		entries, err := collectCompactionMessages([]byte(tc.raw))
		if err != nil {
			t.Fatalf("collect(%s): %v", tc.raw, err)
		}
		status, tokens := "", 0
		if len(entries) > 0 {
			last := entries[len(entries)-1]
			status, tokens = last.Status, last.Tokens
		}
		if status != tc.wantStatus || tokens != tc.wantTokens {
			t.Errorf("collect(%s) = %q/%d, want %q/%d", tc.raw, status, tokens, tc.wantStatus, tc.wantTokens)
		}
	}
}

func TestCollectCompactionMessagesRejectsInvalidJSON(t *testing.T) {
	if _, err := collectCompactionMessages([]byte(`{"data":`)); !errors.Is(err, errInvalidContextResponse) {
		t.Fatalf("invalid JSON error = %v, want invalid context response", err)
	}
}

func TestEnsureCompactionSkippedWhenUnsetZeroOr1x(t *testing.T) {
	var calls atomic.Int32
	stubCompaction(t, func(ctx context.Context, sessionID, uploads, workingDir string, env []string, input opencodeInput) error {
		calls.Add(1)
		return nil
	})
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })

	t.Run("1.x is a no-op", func(t *testing.T) {
		useGeneration(t, 1)
		clearOpencodeCompactionState("ses_a")
		setSessionContextTokensFor("ses_a", "client", 5000)
		if job := ensureCompaction(resumeInput("ses_a", "client", 1000), t.TempDir(), nil); job != nil {
			t.Fatal("1.x must not compact")
		}
		if calls.Load() != 0 {
			t.Fatalf("1.x started %d compaction(s)", calls.Load())
		}
		if got := sessionContextUsed("ses_a", "client"); got != 5000 {
			t.Fatalf("context tokens changed: %d", got)
		}
	})

	t.Run("unset, zero, below threshold, gone or fork", func(t *testing.T) {
		useGeneration(t, 2)
		clearOpencodeCompactionState("ses_a")
		setSessionContextTokensFor("ses_a", "client", 5000)
		if job := ensureCompaction(resumeInput("ses_a", "client", 0), t.TempDir(), nil); job != nil {
			t.Fatal("unset limit must not compact")
		}
		setSessionContextTokensFor("ses_a", "client", 500)
		if job := ensureCompaction(resumeInput("ses_a", "client", 1000), t.TempDir(), nil); job != nil {
			t.Fatal("below threshold must not compact")
		}
		setSessionContextTokensFor("ses_a", "client", 5000)
		gone := resumeInput("ses_a", "client", 1000)
		gone.Gone = true
		if job := ensureCompaction(gone, t.TempDir(), nil); job != nil {
			t.Fatal("a gone session must not compact")
		}
		forked := resumeInput("ses_a", "client", 1000)
		forked.Args = append(forked.Args, "--fork")
		if job := ensureCompaction(forked, t.TempDir(), nil); job != nil {
			t.Fatal("a fork must not compact")
		}
		if calls.Load() != 0 {
			t.Fatalf("skipped cases started %d compaction(s)", calls.Load())
		}
	})
}

// TestDetachedCompactionUsesOwnProviderRoute verifies that when the waiting
// HTTP request is cancelled (running its defer cleanup of the turn's loopback
// proxy route), the detached compaction registered its own route and still
// completes using the external provider config.
func TestDetachedCompactionUsesOwnProviderRoute(t *testing.T) {
	useQuickPolling(t)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"data":[]}`)
	}))
	defer upstream.Close()

	dir := fakeServe(t, "compact-provider")
	clearOpencodeCompactionState("ses_prov")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_prov") })

	maxContext := 1000
	req := &openai.ChatCompletionRequest{
		SessionID:        "client-prov",
		MaxContextTokens: &maxContext,
		Messages:         []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		ProviderConfig: &openai.ProviderConfig{
			Protocol: openai.ProviderProtocolOpenAIChat,
			BaseURL:  upstream.URL + "/v1",
			APIKey:   "sk-real",
			ModelID:  "m",
		},
	}
	cleanup, err := setupOpencodeProvider(req)
	if err != nil {
		t.Fatal(err)
	}
	oldProxy, oldNonce := req.ProviderConfig.ProxyBaseURL, req.ProviderConfig.ProxyNonce
	input, _ := turnInput(req, "opencode/ext/gw/m", "ses_prov", "", "")
	if input.CompactProvider == nil || input.CompactProvider.ProxyBaseURL != "" || input.CompactProvider.ProxyNonce != "" {
		t.Fatalf("CompactProvider must keep the clean provider config: %+v", input.CompactProvider)
	}
	env := cleanEnv(req.EnvVars)
	for k, v := range input.Env {
		env = append(env, k+"="+v)
	}

	// The waiting HTTP request's defer cleanup() runs on disconnect.
	cleanup()
	oldReq, _ := http.NewRequest(http.MethodGet, oldProxy+"/models", nil)
	oldReq.Header.Set("Authorization", "Bearer "+oldNonce)
	if resp, err := http.DefaultClient.Do(oldReq); err != nil || resp.StatusCode != http.StatusNotFound {
		if resp != nil {
			resp.Body.Close()
		}
		t.Fatalf("old proxy route after cleanup: %v %v", resp, err)
	} else {
		resp.Body.Close()
	}

	setSessionContextTokensFor("ses_prov", "client-prov", 5000)
	job := ensureCompaction(input, t.TempDir(), env)
	if job == nil {
		t.Fatal("expected detached compaction to start for provider turn")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("detached compaction did not finish")
	}
	notes := serverNotes(t, dir)
	if !strings.Contains(notes, "provider 200") {
		t.Fatalf("detached compaction's provider route was not usable:\n%s", notes)
	}
	if got := sessionContextUsed("ses_prov", "client-prov"); got != 0 {
		t.Fatalf("context tokens after compaction = %d, want 0", got)
	}
	compactMu.Lock()
	_, failed := compactFails["ses_prov"]
	compactMu.Unlock()
	if failed {
		t.Fatal("successful detached compaction must not leave a cooldown")
	}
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

	useQuickPolling(t)
	useGeneration(t, 2)
	withSessionState(t)
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	setSessionContextTokensFor("ses_a", "client", 5000)

	var notices, keepalives atomic.Int32
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	stubCompaction(t, func(ctx context.Context, sessionID, _, _ string, _ []string, _ opencodeInput) error {
		return compactViaServer(ctx, srv, sessionID,
			func() { notices.Add(1) },
			func() { keepalives.Add(1) })
	})
	in := resumeInput("ses_a", "client", 1000)
	job := ensureCompaction(in, t.TempDir(), nil)
	if job == nil {
		t.Fatal("expected compaction to start")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("compaction did not finish")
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
	if got := sessionContextUsed("ses_a", "client"); got != 0 {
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

	useQuickPolling(t)
	useGeneration(t, 2)
	withSessionState(t)
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	setSessionContextTokensFor("ses_a", "client", 5000)
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	stubCompaction(t, func(ctx context.Context, sessionID, _, _ string, _ []string, _ opencodeInput) error {
		return compactViaServer(ctx, srv, sessionID, nil, nil)
	})
	in := resumeInput("ses_a", "client", 1000)
	job := ensureCompaction(in, t.TempDir(), nil)
	if job == nil {
		t.Fatal("expected compaction to start")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("compaction did not finish")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(msgs) != 2 || msgs[1].ID != "msg_new" || msgs[1].Status != "completed" || msgs[1].Polls < 2 {
		t.Fatalf("new compaction not awaited by snapshot: %+v", msgs)
	}
	if got := sessionContextUsed("ses_a", "client"); got != 0 {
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

	useQuickPolling(t)
	useGeneration(t, 2)
	withSessionState(t)
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	setSessionContextTokensFor("ses_a", "client", 7000)

	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	stubCompaction(t, func(ctx context.Context, sessionID, _, _ string, _ []string, _ opencodeInput) error {
		return compactViaServer(ctx, srv, sessionID, nil, nil)
	})
	in := resumeInput("ses_a", "client", 1000)
	job := ensureCompaction(in, t.TempDir(), nil)
	if job == nil {
		t.Fatal("expected compaction to start")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		t.Fatal("compaction did not finish")
	}
	if got := sessionContextUsed("ses_a", "client"); got != 0 {
		t.Fatalf("context tokens after compaction = %d, want 0", got)
	}
	compactMu.Lock()
	_, failed := compactFails["ses_a"]
	compactMu.Unlock()
	if failed {
		t.Fatal("a successful compaction must not leave a cooldown")
	}
	// The next turn must not compact again before its first step_finish.
	if job := ensureCompaction(in, t.TempDir(), nil); job != nil {
		t.Fatal("pre-compaction token report must not leave the session due")
	}
	mu.Lock()
	defer mu.Unlock()
	if !started || len(messages) != 1 {
		t.Fatalf("compacted again: messages=%v", messages)
	}
}

// TestTransientPollErrorsAreTolerated verifies that a few consecutive
// transient /context poll failures (e.g. 5xx) do not abort compaction.
func TestTransientPollErrorsAreTolerated(t *testing.T) {
	useQuickPolling(t)
	var mu sync.Mutex
	posted := false
	pollsAfterPost := 0
	failures := 0
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			mu.Lock()
			posted = true
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"id":"msg_new"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			mu.Lock()
			if !posted {
				mu.Unlock()
				fmt.Fprint(w, `{"data":{"messages":[]}}`)
				return
			}
			pollsAfterPost++
			if pollsAfterPost <= 2 {
				failures++
				mu.Unlock()
				http.Error(w, "transient failure", http.StatusInternalServerError)
				return
			}
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"messages":[{"id":"msg_new","type":"compaction","status":"completed"}]}}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	if err := compactViaServer(context.Background(), srv, "ses_a", nil, nil); err != nil {
		t.Fatalf("compaction should tolerate transient poll errors: %v", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if failures != 2 {
		t.Fatalf("poll failures = %d, want 2", failures)
	}
}

func TestCompactionPollGivesUpAfterConsecutiveErrors(t *testing.T) {
	useQuickPolling(t)
	var mu sync.Mutex
	posted := false
	failures := 0
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			mu.Lock()
			posted = true
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"id":"msg_new"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			mu.Lock()
			if !posted {
				mu.Unlock()
				fmt.Fprint(w, `{"data":{"messages":[]}}`)
				return
			}
			failures++
			mu.Unlock()
			http.Error(w, "always failing", http.StatusInternalServerError)
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	err := compactViaServer(ctx, srv, "ses_a", nil, nil)
	if err == nil || !strings.Contains(err.Error(), "consecutive times") {
		t.Fatalf("error = %v, want consecutive poll failure", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if failures < maxConsecutivePollErrors {
		t.Fatalf("poll failures = %d, want at least %d", failures, maxConsecutivePollErrors)
	}
}

// TestCompactionFailsFastWhenServerExits verifies that a crashed private
// opencode server fails compaction immediately instead of waiting out the
// 15-minute timeout.
func TestCompactionFailsFastWhenServerExits(t *testing.T) {
	useQuickPolling(t)
	srv := &server{url: "", password: "pw", dir: t.TempDir(), exited: make(chan struct{})}
	var closeOnce sync.Once
	var mu sync.Mutex
	posted := false
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			mu.Lock()
			posted = true
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"id":"msg_new"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			mu.Lock()
			afterPost := posted
			mu.Unlock()
			if !afterPost {
				fmt.Fprint(w, `{"data":{"messages":[]}}`)
				return
			}
			fmt.Fprint(w, `{"data":{"messages":[{"id":"msg_new","type":"compaction","status":"running"}]}}`)
			closeOnce.Do(func() { close(srv.exited) })
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()
	srv.url = ts.URL

	done := make(chan error, 1)
	go func() { done <- compactViaServer(context.Background(), srv, "ses_a", nil, nil) }()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "server exited") {
			t.Fatalf("error = %v, want server exited", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("compaction did not fail fast after the server exited")
	}
}

func TestFetchSessionContextRejectsOversizedResponse(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.Copy(w, io.LimitReader(zeroReader{}, maxContextBytes+1))
	}))
	defer ts.Close()
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	_, err := fetchSessionContext(context.Background(), srv, "ses_a")
	if !errors.Is(err, errContextResponseTooLarge) {
		t.Fatalf("error = %v, want oversized context response", err)
	}
	if !strings.Contains(err.Error(), "context response exceeds 64 MiB limit") {
		t.Fatalf("error text = %q", err.Error())
	}
}

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	for i := range p {
		p[i] = ' '
	}
	return len(p), nil
}

func TestCompactViaServerRejectsInvalidContextJSON(t *testing.T) {
	var mu sync.Mutex
	posted := false
	pollsAfterPost := 0
	var gets atomic.Int32
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/api/session/ses_a/compact":
			mu.Lock()
			posted = true
			mu.Unlock()
			fmt.Fprint(w, `{"data":{"id":"msg_new"}}`)
		case r.Method == http.MethodGet && r.URL.Path == "/api/session/ses_a/context":
			gets.Add(1)
			mu.Lock()
			afterPost := posted
			mu.Unlock()
			if !afterPost {
				fmt.Fprint(w, `{"data":{"messages":[]}}`)
				return
			}
			mu.Lock()
			pollsAfterPost++
			mu.Unlock()
			fmt.Fprint(w, `{"data":`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer ts.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	srv := &server{url: ts.URL, password: "pw", dir: t.TempDir()}
	started := time.Now()
	err := compactViaServer(ctx, srv, "ses_a", nil, nil)
	if !errors.Is(err, errInvalidContextResponse) {
		t.Fatalf("error = %v, want invalid context response", err)
	}
	if time.Since(started) > time.Second {
		t.Fatalf("invalid JSON must fail fast, took %s", time.Since(started))
	}
	mu.Lock()
	defer mu.Unlock()
	if pollsAfterPost != 1 {
		t.Fatalf("polls after invalid JSON = %d, want 1", pollsAfterPost)
	}
}

// TestContextTokensPersistAcrossRestartAndMapsPrune verifies per-session
// context token persistence and bounded pruning of the in-memory maps.
func TestContextTokensPersistAcrossRestartAndMapsPrune(t *testing.T) {
	t.Run("recovers from disk after in-memory state is lost", func(t *testing.T) {
		withSessionState(t)
		clearOpencodeCompactionState("ses_rec")
		t.Cleanup(func() { clearOpencodeCompactionState("ses_rec") })
		setSessionContextTokensFor("ses_rec", "client-rec", 1234)

		path := filepath.Join(sessionStore.AbsDir(), "client-rec", "context_tokens.json")
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("context_tokens.json missing: %v", err)
		}
		var rec persistedContextTokens
		if err := json.Unmarshal(raw, &rec); err != nil || rec.Session != "ses_rec" || rec.Tokens != 1234 {
			t.Fatalf("persisted record = %s (%v)", raw, err)
		}

		sessionContextTokens.Lock()
		delete(sessionContextTokens.m, "ses_rec")
		sessionContextTokens.Unlock()
		if got := sessionContextUsed("ses_rec", "client-rec"); got != 1234 {
			t.Fatalf("recovered context tokens = %d, want 1234", got)
		}

		// A different opencode session bound to the same client session must
		// not inherit the saved count.
		sessionContextTokens.Lock()
		delete(sessionContextTokens.m, "ses_rec")
		sessionContextTokens.Unlock()
		if got := sessionContextUsed("ses_other", "client-rec"); got != 0 {
			t.Fatalf("mismatched session recovered %d, want 0", got)
		}

		// Reset persists zero so a restart after compaction does not re-trigger.
		resetSessionContextTokensFor("ses_rec", "client-rec", 0)
		raw, err = os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(raw, &rec); err != nil || rec.Tokens != 0 {
			t.Fatalf("persisted reset record = %s (%v)", raw, err)
		}
		sessionContextTokens.Lock()
		delete(sessionContextTokens.m, "ses_rec")
		sessionContextTokens.Unlock()
		if got := sessionContextUsed("ses_rec", "client-rec"); got != 0 {
			t.Fatalf("recovered reset tokens = %d, want 0", got)
		}
	})

	t.Run("sessionContextTokens prunes by TTL and size", func(t *testing.T) {
		oldTTL, oldMax := sessionContextTTL, sessionContextMaxEntries
		t.Cleanup(func() { sessionContextTTL, sessionContextMaxEntries = oldTTL, oldMax })

		now := time.Now()
		sessionContextTokens.Lock()
		saved := sessionContextTokens.m
		sessionContextTokens.m = map[string]sessionContextEntry{
			"expired": {tokens: 1, at: now.Add(-oldTTL - time.Hour)},
			"recent":  {tokens: 2, at: now.Add(-time.Hour)},
		}
		pruneSessionContextLocked(now)
		_, hasExpired := sessionContextTokens.m["expired"]
		_, hasRecent := sessionContextTokens.m["recent"]
		if hasExpired || !hasRecent {
			sessionContextTokens.m = saved
			sessionContextTokens.Unlock()
			t.Fatalf("TTL prune kept expired=%v recent=%v", hasExpired, hasRecent)
		}
		// Prune size independently (fresh map with a tiny cap).
		sessionContextTTL = oldTTL
		sessionContextMaxEntries = 3
		sessionContextTokens.m = map[string]sessionContextEntry{}
		for i := 0; i < 5; i++ {
			sessionContextTokens.m[fmt.Sprintf("s%d", i)] = sessionContextEntry{
				tokens: i,
				at:     now.Add(time.Duration(i-5) * time.Minute),
			}
		}
		pruneSessionContextLocked(now)
		if len(sessionContextTokens.m) != 3 {
			sessionContextTokens.m = saved
			sessionContextTokens.Unlock()
			t.Fatalf("size prune left %d entries, want 3", len(sessionContextTokens.m))
		}
		for _, gone := range []string{"s0", "s1"} {
			if _, ok := sessionContextTokens.m[gone]; ok {
				sessionContextTokens.m = saved
				sessionContextTokens.Unlock()
				t.Fatalf("size prune kept oldest entry %s", gone)
			}
		}
		sessionContextTokens.m = saved
		sessionContextTokens.Unlock()
	})

	t.Run("compactFails prunes by TTL and size", func(t *testing.T) {
		oldTTL, oldMax := compactFailTTL, compactFailMaxEntries
		t.Cleanup(func() { compactFailTTL, compactFailMaxEntries = oldTTL, oldMax })

		now := time.Now()
		compactMu.Lock()
		saved := compactFails
		compactFails = map[string]time.Time{
			"expired": now.Add(-oldTTL - time.Hour),
			"recent":  now.Add(-time.Hour),
		}
		pruneCompactFailsLocked(now)
		_, hasExpired := compactFails["expired"]
		_, hasRecent := compactFails["recent"]
		if hasExpired || !hasRecent {
			compactFails = saved
			compactMu.Unlock()
			t.Fatalf("TTL prune kept expired=%v recent=%v", hasExpired, hasRecent)
		}
		compactFailMaxEntries = 3
		compactFails = map[string]time.Time{}
		for i := 0; i < 5; i++ {
			compactFails[fmt.Sprintf("s%d", i)] = now.Add(time.Duration(i-5) * time.Minute)
		}
		pruneCompactFailsLocked(now)
		if len(compactFails) != 3 {
			compactFails = saved
			compactMu.Unlock()
			t.Fatalf("size prune left %d entries, want 3", len(compactFails))
		}
		for _, gone := range []string{"s0", "s1"} {
			if _, ok := compactFails[gone]; ok {
				compactFails = saved
				compactMu.Unlock()
				t.Fatalf("size prune kept oldest entry %s", gone)
			}
		}
		compactFails = saved
		compactMu.Unlock()
	})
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
	useQuickPolling(t)
	dir := fakeServe(t, "compact")
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	if err := bindings.Set("client", "ses_a"); err != nil {
		t.Fatal(err)
	}
	setSessionContextTokensFor("ses_a", "client", 5000)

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
	if got := sessionContextUsed("ses_a", "client"); got != 100 {
		t.Fatalf("context tokens after the turn = %d, want the step's 100", got)
	}
	// The turn's step_finish persisted the observed context for this session.
	raw, err := os.ReadFile(filepath.Join(sessionStore.AbsDir(), "client", "context_tokens.json"))
	if err != nil {
		t.Fatalf("context_tokens.json missing: %v", err)
	}
	var rec persistedContextTokens
	if err := json.Unmarshal(raw, &rec); err != nil || rec.Session != "ses_a" || rec.Tokens != 100 {
		t.Fatalf("persisted record = %s (%v)", raw, err)
	}
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	if string(calls) != "serve --stdio\nserve --stdio\nrun --server\n" {
		t.Fatalf("calls=%q", calls)
	}
}

func TestHandlerFailedCompactionCooldown(t *testing.T) {
	useQuickPolling(t)
	dir := fakeServe(t, "compact-fail")
	clearOpencodeCompactionState("ses_a")
	t.Cleanup(func() { clearOpencodeCompactionState("ses_a") })
	if err := bindings.Set("client", "ses_a"); err != nil {
		t.Fatal(err)
	}
	setSessionContextTokensFor("ses_a", "client", 5000)

	body := runBoundTurn(t, "client", 1000, true)
	if !strings.Contains(body, "answer after failed compaction") {
		t.Fatalf("failed compaction must not fail the turn:\n%s", body)
	}
	// The turn's step reports a full context again, so the next request would
	// compact unless the failure cooldown holds.
	if got := sessionContextUsed("ses_a", "client"); got < 1000 {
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
	in := resumeInput("ses_a", "client", 1000)
	if job := ensureCompaction(in, t.TempDir(), nil); job != nil {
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
	// is allowed.
	compactMu.Lock()
	compactFails["ses_a"] = time.Now().Add(-compactRetryAfter + time.Minute)
	compactMu.Unlock()
	if job := ensureCompaction(in, t.TempDir(), nil); job != nil {
		t.Fatal("cooldown ended early")
	}
	compactMu.Lock()
	compactFails["ses_a"] = time.Now().Add(-compactRetryAfter - time.Second)
	compactMu.Unlock()
	prev := runCompaction
	started := make(chan struct{}, 1)
	runCompaction = func(ctx context.Context, sessionID, uploads, workingDir string, env []string, input opencodeInput) error {
		started <- struct{}{}
		return errors.New("probe")
	}
	job := ensureCompaction(in, t.TempDir(), nil)
	if job == nil {
		runCompaction = prev
		t.Fatal("cooldown must end after compactRetryAfter")
	}
	if !awaitCompaction(context.Background(), job, nil) {
		runCompaction = prev
		t.Fatal("probe compaction did not finish")
	}
	runCompaction = prev
	select {
	case <-started:
	default:
		t.Fatal("compaction did not start after the cooldown")
	}
	// The probe failure recorded a new cooldown; expire it so the next turn
	// makes a real (failing) compaction attempt.
	compactMu.Lock()
	compactFails["ses_a"] = time.Now().Add(-compactRetryAfter - time.Second)
	compactMu.Unlock()
	if body := runBoundTurn(t, "client", 1000, true); !strings.Contains(body, "answer after failed compaction") {
		t.Fatalf("third turn failed:\n%s", body)
	}
	raw, _ = os.ReadFile(notesPath)
	if got := strings.Count(string(raw), "compact ses_a"); got != 2 {
		t.Fatalf("compact attempts after cooldown = %d:\n%s", got, raw)
	}
}
