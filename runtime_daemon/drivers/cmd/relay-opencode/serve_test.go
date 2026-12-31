package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// fakeServe stands in for opencode 2.x: the test binary runs again as
// `opencode serve`, and as `opencode run` playing one scenario against it.
func fakeServe(t *testing.T, scenario string) (dir string) {
	t.Helper()
	useGeneration(t, 2)
	dir = fakeOpencode(t, fmt.Sprintf(`echo "$1" "$2" >> "$(dirname "$0")/calls.txt"
FAKE_OPENCODE_DIR="$(dirname "$0")" FAKE_OPENCODE_SCENARIO=%s exec %q "$@"
`, scenario, os.Args[0]))
	withSessionState(t)
	return dir
}

// fakeOpencodeMain is the fake CLI; false when this process is a test run.
func fakeOpencodeMain() bool {
	dir := os.Getenv("FAKE_OPENCODE_DIR")
	if dir == "" {
		return false
	}
	switch os.Args[1] {
	case "serve":
		fakeServer(dir, os.Getenv("FAKE_OPENCODE_SCENARIO"))
	case "run":
		fakeRun(os.Getenv("FAKE_OPENCODE_SCENARIO"), os.Args[2:])
	}
	return true
}

func fakeServer(dir, scenario string) {
	var mu sync.Mutex
	inbox, watchers, prompts := []string{}, []chan string{}, 0
	type fakeCompaction struct {
		ID, Status string
		Polls      int
	}
	compactions := []*fakeCompaction{}
	note := func(format string, args ...any) {
		f, _ := os.OpenFile(filepath.Join(dir, "server.txt"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
		defer f.Close()
		fmt.Fprintf(f, format+"\n", args...)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /api/event", func(w http.ResponseWriter, r *http.Request) {
		switch scenario {
		case "events-refused":
			http.Error(w, "broken", http.StatusInternalServerError)
			return
		case "events-silent":
			<-r.Context().Done()
			return
		}
		events := make(chan string, 16)
		mu.Lock()
		watchers = append(watchers, events)
		mu.Unlock()
		fmt.Fprint(w, "data: {\"type\":\"server.connected\"}\n\n")
		w.(http.Flusher).Flush()
		for {
			select {
			case ev := <-events:
				fmt.Fprintf(w, "data: %s\n\n", ev)
				w.(http.Flusher).Flush()
			case <-r.Context().Done():
				return
			}
		}
	})
	mux.HandleFunc("POST /emit", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		mu.Lock()
		defer mu.Unlock()
		for _, events := range watchers {
			events <- string(raw)
		}
	})
	mux.HandleFunc("POST /api/session/{id}/prompt", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if bytes.Contains(raw, []byte("refuse me")) {
			http.Error(w, "no", http.StatusBadRequest)
			return
		}
		mu.Lock()
		defer mu.Unlock()
		prompts++
		id := fmt.Sprintf("msg_%d", prompts)
		inbox = append(inbox, id)
		note("prompt %s %s", r.PathValue("id"), raw)
		fmt.Fprintf(w, `{"data":{"id":%q}}`, id)
	})
	mux.HandleFunc("GET /inbox", func(w http.ResponseWriter, _ *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		json.NewEncoder(w).Encode(inbox)
	})
	mux.HandleFunc("DELETE /api/session/{id}/inbox/{inbox}", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		inbox = inbox[:0]
		note("cancel %s", r.PathValue("inbox"))
	})
	mux.HandleFunc("DELETE /api/session/global/form/{form}", func(w http.ResponseWriter, r *http.Request) {
		note("cancel form %s", r.PathValue("form"))
	})
	mux.HandleFunc("POST /api/session/{id}/compact", func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		note("compact %s %s", r.PathValue("id"), strings.TrimSpace(string(raw)))
		if scenario == "compact-provider" {
			status := "missing"
			var cfg struct {
				Provider map[string]struct {
					Options struct {
						BaseURL string `json:"baseURL"`
					} `json:"options"`
				} `json:"provider"`
			}
			if json.Unmarshal([]byte(os.Getenv("OPENCODE_CONFIG_CONTENT")), &cfg) == nil {
				if p, ok := cfg.Provider["coreman_ext"]; ok && p.Options.BaseURL != "" {
					req, _ := http.NewRequest(http.MethodGet, p.Options.BaseURL+"/models", nil)
					req.Header.Set("Authorization", "Bearer "+os.Getenv("COREMAN_EXT_API_KEY"))
					if resp, err := http.DefaultClient.Do(req); err == nil {
						resp.Body.Close()
						status = fmt.Sprint(resp.StatusCode)
					} else {
						status = err.Error()
					}
				}
			}
			note("provider %s", status)
		}
		if scenario == "compact-fail" {
			http.Error(w, "compaction failed", http.StatusInternalServerError)
			return
		}
		mu.Lock()
		id := fmt.Sprintf("msg_compact_%d", len(compactions)+1)
		compactions = append(compactions, &fakeCompaction{ID: id, Status: "running"})
		mu.Unlock()
		if scenario == "compact-no-id" {
			fmt.Fprint(w, `{"data":{"status":"running"}}`)
			return
		}
		fmt.Fprintf(w, `{"data":{"id":%q,"status":"running"}}`, id)
	})
	mux.HandleFunc("GET /api/session/{id}/context", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		var messages []map[string]any
		latest := "none"
		for _, c := range compactions {
			if c.Status == "running" {
				c.Polls++
				switch {
				case scenario == "compact-status-fail" && c.Polls >= 2:
					c.Status = "failed"
				case c.Polls >= 3:
					c.Status = "completed"
				}
			}
			latest = c.Status
			entry := map[string]any{"id": c.ID, "type": "compaction", "status": c.Status}
			if c.Status == "completed" {
				// Reports the pre-compaction tokens fed to the summarizer.
				entry["tokens"] = map[string]any{"input": 5000, "cache": map[string]any{"read": 0}}
			}
			messages = append(messages, entry)
		}
		mu.Unlock()
		note("context %s %s", r.PathValue("id"), latest)
		if messages == nil {
			messages = []map[string]any{}
		}
		json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"messages": messages}})
	})
	listener, _ := net.Listen("tcp", "127.0.0.1:0")
	password := os.Getenv("OPENCODE_PASSWORD")
	go http.Serve(listener, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { //nolint:errcheck
		if user, pass, _ := r.BasicAuth(); user != "opencode" || pass != password || password == "" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		mux.ServeHTTP(w, r)
	}))
	if scenario != "silent" {
		fmt.Printf("{\"url\":\"http://%s\"}\n", listener.Addr())
	}
	io.Copy(io.Discard, os.Stdin) //nolint:errcheck
	note("closed")
}

func fakeRun(scenario string, args []string) {
	io.Copy(io.Discard, os.Stdin) //nolint:errcheck
	base := ""
	for i, arg := range args {
		if arg == "--server" {
			base = args[i+1]
		}
	}
	call := func(method, path, body string) string {
		req, _ := http.NewRequest(method, base+path, strings.NewReader(body))
		req.SetBasicAuth("opencode", os.Getenv("OPENCODE_PASSWORD"))
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			return err.Error()
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		return strings.TrimSpace(string(raw))
	}
	delivered := func(id string) {
		call("POST", "/emit", `{"type":"session.inbox.delivered","data":{"sessionID":"ses_a","inboxID":"`+id+`"}}`)
		time.Sleep(50 * time.Millisecond)
	}
	waiting := func(want bool) {
		for i := 0; i < 500 && (call("GET", "/inbox", "") != "[]") != want; i++ {
			time.Sleep(10 * time.Millisecond)
		}
	}
	step := func(text, reason string) {
		fmt.Println(`{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}`)
		fmt.Println(`{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"` + text + `"}}`)
		fmt.Println(`{"type":"step_finish","sessionID":"ses_a","part":{"reason":"` + reason + `","tokens":{"input":1,"output":1,"cache":{}}}}`)
	}
	stopped := make(chan os.Signal, 1)
	signal.Notify(stopped, syscall.SIGINT)
	delivered("msg_first")
	noteRun := func(line string) {
		f, err := os.OpenFile(filepath.Join(os.Getenv("FAKE_OPENCODE_DIR"), "server.txt"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
		if err == nil {
			fmt.Fprintln(f, line)
			f.Close()
		}
	}
	switch scenario {
	case "compact", "compact-fail":
		noteRun("run-start")
		answer, input := "compacted answer", 100
		if scenario == "compact-fail" {
			answer, input = "answer after failed compaction", 5000
		}
		fmt.Println(`{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}`)
		fmt.Printf("{\"type\":\"text\",\"sessionID\":\"ses_a\",\"part\":{\"type\":\"text\",\"text\":%q}}\n", answer)
		fmt.Printf("{\"type\":\"step_finish\",\"sessionID\":\"ses_a\",\"part\":{\"reason\":\"stop\",\"tokens\":{\"input\":%d,\"output\":1,\"cache\":{\"read\":0}}}}\n", input)
	case "steered":
		step("one", "tool-calls")
		waiting(true)
		delivered("msg_1")
		step("two", "stop")
	case "late":
		step("one", "stop")
		waiting(true)
		delivered("msg_1")
	case "unread":
		step("one", "stop")
		waiting(true)
	case "stopped":
		step("one", "tool-calls")
		<-stopped
		waiting(false) // as opencode does
	case "form":
		call("POST", "/emit", `{"type":"form.created","data":{"form":{"id":"frm_own","sessionID":"ses_a"}}}`)
		call("POST", "/emit", `{"type":"form.created","data":{"form":{"id":"frm_mcp","sessionID":"global"}}}`)
		time.Sleep(200 * time.Millisecond)
		step("one", "stop")
	}
}

func postSteer(sessionID, steerID, content string) int {
	rec := httptest.NewRecorder()
	body := fmt.Sprintf(`{"session_id":%q,"steer_id":%q,"content":%s}`, sessionID, steerID, content)
	steerHandler(rec, httptest.NewRequest("POST", "/steer", strings.NewReader(body)))
	return rec.Code
}

// serveTurn runs one streamed turn and calls during once its first text is out.
func serveTurn(t *testing.T, ctx context.Context, uploads string, during func()) string {
	t.Helper()
	req := &openai.ChatCompletionRequest{SessionID: "client", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	in := buildInput(req, "opencode/opencode-go/m", "", uploads, "")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		handleStreamResponse(w, r, in, "r", 1, "m", false, "", nil, "client", nil)
	}))
	defer srv.Close()
	hreq, _ := http.NewRequestWithContext(ctx, "POST", srv.URL, nil)
	resp, err := http.DefaultClient.Do(hreq)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out strings.Builder
	s := bufio.NewScanner(resp.Body)
	for s.Scan() {
		out.WriteString(s.Text() + "\n")
		if during != nil && strings.Contains(s.Text(), `"content":"one"`) {
			during()
			during = nil
		}
	}
	return out.String()
}

func serverNotes(t *testing.T, dir string) string {
	t.Helper()
	for i := 0; i < 300; i++ {
		if raw, _ := os.ReadFile(filepath.Join(dir, "server.txt")); strings.Contains(string(raw), "closed") {
			return string(raw)
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("the server was not closed")
	return ""
}

func TestSteerJoinsTheRunningTurn(t *testing.T) {
	dir := fakeServe(t, "steered")
	uploads := t.TempDir()
	body := serveTurn(t, context.Background(), uploads, func() {
		if code := postSteer("client", "s0", `"refuse me"`); code != http.StatusConflict {
			t.Errorf("refused: %d", code)
		}
		picture := `[{"type":"text","text":"use B"},{"type":"image_url","image_url":{"url":"data:image/png;base64,iVBORw0KGgo="}}]`
		for range 2 { // the same id is added once
			if code := postSteer("client", "s1", picture); code != http.StatusOK {
				t.Errorf("steer: %d", code)
			}
		}
	})
	one, frame, two := strings.Index(body, `"content":"one"`), strings.Index(body, `"x_runtime":{"steered":"s1"}`), strings.Index(body, `"content":"two"`)
	if one < 0 || frame < one || two < frame || strings.Count(body, "steered") != 1 || !strings.Contains(body[frame:two], `"content":"\n\n"`) {
		t.Fatal(body)
	}
	notes := serverNotes(t, dir)
	if strings.Count(notes, "prompt ses_a") != 1 || strings.Contains(notes, "cancel") ||
		!strings.Contains(notes, `"delivery":"steer"`) || !strings.Contains(notes, `"uri":"file://`+uploads) || !strings.Contains(notes, "use B") {
		t.Fatal(notes)
	}
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	if string(calls) != "serve --stdio\nrun --server\n" {
		t.Fatalf("calls=%q", calls)
	}
	if code := postSteer("client", "s2", `"too late"`); code != http.StatusNotFound {
		t.Fatalf("after the turn: %d", code)
	}
}

func TestSteerNotReadStaysTheCallers(t *testing.T) {
	for scenario, cancelled := range map[string]bool{"late": false, "unread": true} {
		t.Run(scenario, func(t *testing.T) {
			dir := fakeServe(t, scenario)
			body := serveTurn(t, context.Background(), "", func() { postSteer("client", "s1", `"more"`) })
			if strings.Contains(body, "steered") || !strings.Contains(body, `"finish_reason":"stop"`) {
				t.Fatal(body)
			}
			if notes := serverNotes(t, dir); strings.Contains(notes, "cancel msg_1") != cancelled {
				t.Fatal(notes)
			}
		})
	}
}

func TestStopTakesUnreadMessagesBack(t *testing.T) {
	dir := fakeServe(t, "stopped")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	begun := time.Now()
	serveTurn(t, ctx, "", func() {
		if code := postSteer("client", "s1", `"more"`); code != http.StatusOK {
			t.Errorf("steer: %d", code)
		}
		cancel()
	})
	if notes := serverNotes(t, dir); !strings.Contains(notes, "cancel msg_1") || time.Since(begun) > 7*time.Second { // 8 s would be the kill
		t.Fatalf("%s after %s", notes, time.Since(begun))
	}
}

func TestRequestsForInputOfMCPServersAreCancelled(t *testing.T) {
	dir := fakeServe(t, "form")
	serveTurn(t, context.Background(), "", nil)
	if notes := serverNotes(t, dir); !strings.Contains(notes, "cancel form frm_mcp") || strings.Contains(notes, "frm_own") {
		t.Fatal(notes)
	}
}

func TestServerThatDoesNotStartFailsTheTurn(t *testing.T) {
	useGeneration(t, 2)
	fakeOpencode(t, "echo 'Error: no space left' >&2\nexit 1\n")
	withSessionState(t)
	_, err := launchOpencode(opencodeInput{SessionID: "client"}, "", nil)
	if err == nil || !strings.Contains(err.Error(), "no space left") {
		t.Fatal(err)
	}
}

// serverThat replaces the server with a program that notes when it was closed.
func serverThat(t *testing.T, behaviour string) (dir string) {
	t.Helper()
	old := serveStartTimeout
	serveStartTimeout = 2 * time.Second
	t.Cleanup(func() { serveStartTimeout = old })
	return fakeServe(t, behaviour)
}

func TestServerThatFailsToComeUpFailsTheTurn(t *testing.T) {
	for behaviour, want := range map[string]string{
		"silent":         "opencode serve did not start",
		"events-refused": "opencode serve events: 500",
		"events-silent":  "opencode serve events: no answer within",
	} {
		t.Run(behaviour, func(t *testing.T) {
			dir := serverThat(t, behaviour)
			failed := make(chan error, 1)
			go func() {
				_, err := launchOpencode(opencodeInput{SessionID: "client"}, "", nil)
				failed <- err
			}()
			select {
			case err := <-failed:
				if err == nil || !strings.Contains(err.Error(), want) {
					t.Fatal(err)
				}
			case <-time.After(20 * time.Second):
				t.Fatal("the turn waits for the server forever")
			}
			serverNotes(t, dir)
			servers.Lock()
			defer servers.Unlock()
			if servers.m["client"] != nil {
				t.Fatal("a server that did not come up takes messages")
			}
		})
	}
}

func TestSteerCapabilityFollowsTheCLI(t *testing.T) {
	fakeOpencode(t, "exit 0\n")
	for major, want := range map[int]bool{1: false, 2: true} {
		useGeneration(t, major)
		rec := httptest.NewRecorder()
		healthHandler(rec, httptest.NewRequest("GET", "/health", nil))
		var health struct{ Capabilities map[string]bool }
		if err := json.Unmarshal(rec.Body.Bytes(), &health); err != nil || health.Capabilities["turn_steer_v1"] != want || health.Capabilities["turn_steer_media_v1"] != want {
			t.Fatalf("%d: %s", major, rec.Body)
		}
	}
}
