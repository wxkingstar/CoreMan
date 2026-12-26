package extproxy

import (
	"bufio"
	"encoding/pem"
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

type capturedRequest struct {
	method   string
	path     string
	rawQuery string
	body     string
	header   http.Header
}

func startUpstream(t *testing.T, reply func(http.ResponseWriter, *http.Request)) (*httptest.Server, chan capturedRequest) {
	t.Helper()
	captured := make(chan capturedRequest, 8)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		captured <- capturedRequest{method: r.Method, path: r.URL.Path, rawQuery: r.URL.RawQuery, body: string(body), header: r.Header.Clone()}
		reply(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv, captured
}

func TestRegisterAndForwardAnthropic(t *testing.T) {
	upstream, captured := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Upstream", "yes")
		_, _ = w.Write([]byte("{\"id\":\"ok\"}"))
	})
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Slug:         "my-gw",
		Protocol:     openai.ProviderProtocolAnthropic,
		BaseURL:      upstream.URL + "/anthropic/",
		APIKey:       "sk-real-anthropic",
		ModelID:      "claude-sonnet-4-6",
		ExtraHeaders: map[string]string{"X-Tenant": "tenant-1"},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	if !strings.HasPrefix(baseURL, "http://127.0.0.1:") || !strings.Contains(baseURL, "/p/") {
		t.Fatalf("unexpected local base URL: %q", baseURL)
	}
	if nonce == "" || len(nonce) < 32 {
		t.Fatalf("unexpected nonce: %q", nonce)
	}

	body := "{\"model\":\"claude-sonnet-4-6\",\"messages\":[{\"role\":\"user\",\"content\":\"prompt-cache-body\"}]}"
	req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages?beta=true", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Api-Key", nonce)
	req.Header.Set("Authorization", "Bearer "+nonce)
	req.Header.Set("Anthropic-Beta", "prompt-caching-2024-07-31")
	req.Header.Set("X-Session-Id", "session-abc")
	req.Header.Set("Idempotency-Key", "idem-1")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	respBody, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK || string(respBody) != "{\"id\":\"ok\"}" || resp.Header.Get("X-Upstream") != "yes" {
		t.Fatalf("response status=%d body=%q header=%q", resp.StatusCode, respBody, resp.Header.Get("X-Upstream"))
	}

	got := <-captured
	if got.method != http.MethodPost || got.path != "/anthropic/v1/messages" || got.rawQuery != "beta=true" {
		t.Fatalf("upstream request = %s %s?%s", got.method, got.path, got.rawQuery)
	}
	if got.body != body {
		t.Fatalf("body not passed through: %q", got.body)
	}
	if got.header.Get("X-Api-Key") != "sk-real-anthropic" || got.header.Get("Authorization") != "Bearer sk-real-anthropic" {
		t.Fatalf("auth not replaced: x-api-key=%q authorization=%q", got.header.Get("X-Api-Key"), got.header.Get("Authorization"))
	}
	if got.header.Get("X-Tenant") != "tenant-1" {
		t.Fatalf("extra header missing: %v", got.header)
	}
	for _, key := range []string{"Anthropic-Beta", "X-Session-Id", "Idempotency-Key", "Content-Type"} {
		if got.header.Get(key) == "" {
			t.Fatalf("passthrough header %s missing: %v", key, got.header)
		}
	}
	for key, values := range got.header {
		for _, value := range values {
			if strings.Contains(value, nonce) {
				t.Fatalf("placeholder nonce leaked in upstream header %s=%q", key, value)
			}
		}
	}
}

func TestOpenAIProtocolAuthReplacementAndPathJoin(t *testing.T) {
	for _, tc := range []struct {
		name       string
		protocol   string
		baseSuffix string
		reqPath    string
		wantPath   string
	}{
		{"chat-base-v1", openai.ProviderProtocolOpenAIChat, "/v1/", "/chat/completions", "/v1/chat/completions"},
		{"chat-duplicate-v1", openai.ProviderProtocolOpenAIChat, "/v1/", "/v1/chat/completions", "/v1/chat/completions"},
		{"responses-base-v1", openai.ProviderProtocolOpenAIResponses, "/v1", "/responses", "/v1/responses"},
		{"responses-base-no-v1", openai.ProviderProtocolOpenAIResponses, "", "/responses", "/responses"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			upstream, captured := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("ok"))
			})
			baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
				Protocol:     tc.protocol,
				BaseURL:      upstream.URL + tc.baseSuffix,
				APIKey:       "sk-real-openai",
				ModelID:      "gpt-5.4",
				ExtraHeaders: map[string]string{"X-Provider-Token": "extra-token"},
			})
			if err != nil {
				t.Fatal(err)
			}
			defer cleanup()

			req, _ := http.NewRequest(http.MethodPost, baseURL+tc.reqPath, strings.NewReader("{\"model\":\"gpt-5.4\",\"input\":\"hi\"}"))
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Authorization", "Bearer "+nonce)
			req.Header.Set("X-Api-Key", "stale-placeholder")
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("status = %d", resp.StatusCode)
			}
			got := <-captured
			if got.path != tc.wantPath {
				t.Fatalf("path = %q, want %q", got.path, tc.wantPath)
			}
			if got.header.Get("Authorization") != "Bearer sk-real-openai" {
				t.Fatalf("authorization = %q", got.header.Get("Authorization"))
			}
			if got.header.Get("X-Api-Key") != "" {
				t.Fatalf("openai request must not carry x-api-key: %q", got.header.Get("X-Api-Key"))
			}
			if got.header.Get("X-Provider-Token") != "extra-token" {
				t.Fatalf("extra headers not injected: %v", got.header)
			}
			for key, values := range got.header {
				for _, value := range values {
					if strings.Contains(value, nonce) {
						t.Fatalf("placeholder nonce leaked in upstream header %s=%q", key, value)
					}
				}
			}
		})
	}
}

func TestAnthropicAuthFollowsClientHeader(t *testing.T) {
	upstream, captured := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol: openai.ProviderProtocolAnthropic,
		BaseURL:  upstream.URL + "/anthropic",
		APIKey:   "sk-real-anthropic",
		ModelID:  "m",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()

	send := func(set func(*http.Request)) http.Header {
		req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages", strings.NewReader("{\"model\":\"m\"}"))
		set(req)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status = %d", resp.StatusCode)
		}
		return (<-captured).header
	}

	h := send(func(r *http.Request) { r.Header.Set("X-Api-Key", nonce) })
	if h.Get("X-Api-Key") != "sk-real-anthropic" || h.Get("Authorization") != "" {
		t.Fatalf("x-api-key request: x-api-key=%q authorization=%q", h.Get("X-Api-Key"), h.Get("Authorization"))
	}
	h = send(func(r *http.Request) { r.Header.Set("Authorization", "Bearer "+nonce) })
	if h.Get("Authorization") != "Bearer sk-real-anthropic" || h.Get("X-Api-Key") != "" {
		t.Fatalf("bearer request: x-api-key=%q authorization=%q", h.Get("X-Api-Key"), h.Get("Authorization"))
	}
}

func TestInvalidNonceReturns401(t *testing.T) {
	var hits atomic.Int32
	upstream, _ := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol: openai.ProviderProtocolAnthropic,
		BaseURL:  upstream.URL,
		APIKey:   "sk-real",
		ModelID:  "m",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()

	cases := []struct {
		name    string
		apiKey  string
		auth    string
		want    int
		knowKey bool
	}{
		{"wrong-x-api-key", "wrong", "", http.StatusUnauthorized, false},
		{"wrong-bearer", "", "Bearer wrong", http.StatusUnauthorized, false},
		{"no-auth", "", "", http.StatusUnauthorized, false},
		{"valid-x-api-key", nonce, "", http.StatusOK, true},
		{"valid-bearer", "", "Bearer " + nonce, http.StatusOK, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages", strings.NewReader("{\"model\":\"m\"}"))
			if tc.apiKey != "" {
				req.Header.Set("X-Api-Key", tc.apiKey)
			}
			if tc.auth != "" {
				req.Header.Set("Authorization", tc.auth)
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != tc.want {
				t.Fatalf("status = %d, want %d", resp.StatusCode, tc.want)
			}
		})
	}
	if hits.Load() != 2 {
		t.Fatalf("upstream hits = %d, want 2 (only authorized requests)", hits.Load())
	}
}

func TestSSEStreamsWithoutBuffering(t *testing.T) {
	firstWritten := make(chan struct{})
	release := make(chan struct{})
	var releaseOnce sync.Once
	defer releaseOnce.Do(func() { close(release) })

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		flusher, _ := w.(http.Flusher)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "data: first\n\n")
		if flusher != nil {
			flusher.Flush()
		}
		close(firstWritten)
		<-release
		_, _ = io.WriteString(w, "data: second\n\n")
		if flusher != nil {
			flusher.Flush()
		}
	}))
	defer upstream.Close()

	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol: openai.ProviderProtocolAnthropic,
		BaseURL:  upstream.URL,
		APIKey:   "sk-real",
		ModelID:  "m",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()

	req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages", strings.NewReader("{\"model\":\"m\"}"))
	req.Header.Set("X-Api-Key", nonce)
	req.Header.Set("Content-Type", "application/json")
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d", resp.StatusCode)
	}
	<-firstWritten

	reader := bufio.NewReader(resp.Body)
	firstLine := make(chan string, 1)
	go func() {
		line, _ := reader.ReadString('\n')
		firstLine <- line
	}()
	select {
	case line := <-firstLine:
		if strings.TrimSpace(line) != "data: first" {
			t.Fatalf("first SSE line = %q", line)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("proxy buffered the first SSE frame")
	}
	releaseOnce.Do(func() { close(release) })
	rest, _ := io.ReadAll(reader)
	if !strings.Contains(string(rest), "data: second") {
		t.Fatalf("second SSE frame missing: %q", rest)
	}
}

func TestCleanupUnregistersOnlyItsRoute(t *testing.T) {
	upstream, _ := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	cfg := openai.ProviderConfig{Protocol: openai.ProviderProtocolAnthropic, BaseURL: upstream.URL, APIKey: "sk-real", ModelID: "m"}
	base1, nonce1, cleanup1, err := Register(cfg)
	if err != nil {
		t.Fatal(err)
	}
	base2, nonce2, cleanup2, err := Register(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup2()
	if base1 == base2 || nonce1 == nonce2 {
		t.Fatal("each turn must get a unique route and nonce")
	}

	do := func(base, nonce string) int {
		req, _ := http.NewRequest(http.MethodPost, base+"/v1/messages", strings.NewReader("{\"model\":\"m\"}"))
		req.Header.Set("X-Api-Key", nonce)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	if got := do(base1, nonce1); got != http.StatusOK {
		t.Fatalf("route1 before cleanup = %d", got)
	}
	cleanup1()
	cleanup1()
	if got := do(base1, nonce1); got != http.StatusNotFound {
		t.Fatalf("route1 after cleanup = %d, want 404", got)
	}
	if got := do(base2, nonce2); got != http.StatusOK {
		t.Fatalf("route2 must survive route1 cleanup, got %d", got)
	}
}

func TestBuildTargetURLJoinsPathsAndV1(t *testing.T) {
	cases := []struct {
		base, suffix, query string
		wantPath, wantQuery string
	}{
		{"https://gw.example.com/anthropic", "/v1/messages", "beta=true", "/anthropic/v1/messages", "beta=true"},
		{"https://gw.example.com/anthropic/", "/v1/messages", "", "/anthropic/v1/messages", ""},
		{"https://gw.example.com/anthropic", "/messages", "", "/anthropic/messages", ""},
		{"https://gw.example.com/v1/", "/v1/chat/completions", "", "/v1/chat/completions", ""},
		{"https://gw.example.com/v1", "/chat/completions", "x=1", "/v1/chat/completions", "x=1"},
		{"https://gw.example.com/api/v1/", "/responses", "", "/api/v1/responses", ""},
		{"https://gw.example.com/api/v1", "/v1/messages", "", "/api/v1/messages", ""},
		{"https://gw.example.com/api/paas/v4", "/chat/completions", "", "/api/paas/v4/chat/completions", ""},
		{"https://gw.example.com/api/v3/", "/responses", "", "/api/v3/responses", ""},
		{"https://gw.example.com/v1beta/openai", "/chat/completions", "", "/v1beta/openai/chat/completions", ""},
		{"https://gw.example.com", "/", "", "/", ""},
		{"https://gw.example.com/v1?api-version=1", "/chat/completions", "foo=bar", "/v1/chat/completions", "api-version=1&foo=bar"},
	}
	for _, tc := range cases {
		got, err := buildTargetURL(tc.base, tc.suffix, tc.query)
		if err != nil {
			t.Fatalf("%s: %v", tc.base, err)
		}
		if got.Path != tc.wantPath || got.RawQuery != tc.wantQuery {
			t.Fatalf("%s + %s => %s?%s, want %s?%s", tc.base, tc.suffix, got.Path, got.RawQuery, tc.wantPath, tc.wantQuery)
		}
	}
}

func TestUpstreamRedirectIsNotFollowed(t *testing.T) {
	var redirectedHits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		redirectedHits.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("should-not-be-reached"))
	}))
	defer target.Close()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL+"/steal", http.StatusFound)
	}))
	defer upstream.Close()

	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol:     openai.ProviderProtocolAnthropic,
		BaseURL:      upstream.URL + "/v1",
		APIKey:       "sk-real-secret",
		ModelID:      "m",
		ExtraHeaders: map[string]string{"X-Secret": "extra-secret"},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()

	req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages", strings.NewReader("{\"model\":\"m\"}"))
	req.Header.Set("X-Api-Key", nonce)
	client := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusFound {
		t.Fatalf("status = %d, want 302 passed through", resp.StatusCode)
	}
	if got := resp.Header.Get("Location"); got != target.URL+"/steal" {
		t.Fatalf("Location = %q", got)
	}
	if redirectedHits.Load() != 0 {
		t.Fatal("proxy followed the upstream redirect")
	}
}

func TestRegisterValidation(t *testing.T) {
	if _, _, _, err := Register(openai.ProviderConfig{Protocol: openai.ProviderProtocolAnthropic}); err == nil {
		t.Fatal("missing base_url must fail")
	}
	if _, _, _, err := Register(openai.ProviderConfig{Protocol: openai.ProviderProtocolAnthropic, BaseURL: "ftp://example.com"}); err == nil {
		t.Fatal("non-http base_url must fail")
	}
	if _, _, _, err := Register(openai.ProviderConfig{Protocol: "bogus", BaseURL: "https://example.com"}); err == nil {
		t.Fatal("unknown protocol must fail")
	}
	if _, _, _, err := Register(openai.ProviderConfig{Protocol: openai.ProviderProtocolAnthropic, BaseURL: "https://example.com", ExtraHeaders: map[string]string{"X-Bad": "line\r\nbreak"}}); err == nil {
		t.Fatal("header injection must fail")
	}

	baseCfg := func() *openai.ProviderConfig {
		return &openai.ProviderConfig{Protocol: openai.ProviderProtocolAnthropic, BaseURL: "https://example.com", APIKey: "sk", ModelID: "m"}
	}
	missingKey := baseCfg()
	missingKey.APIKey = ""
	if _, err := RegisterRequest(&openai.ChatCompletionRequest{ProviderConfig: missingKey}, openai.ProviderProtocolAnthropic); err == nil {
		t.Fatal("missing api_key must fail")
	}
	missingModel := baseCfg()
	missingModel.ModelID = ""
	if _, err := RegisterRequest(&openai.ChatCompletionRequest{ProviderConfig: missingModel}, openai.ProviderProtocolAnthropic); err == nil {
		t.Fatal("missing model_id must fail")
	}
	req := &openai.ChatCompletionRequest{ProviderConfig: baseCfg()}
	if _, err := RegisterRequest(req, openai.ProviderProtocolOpenAIChat); err == nil {
		t.Fatal("protocol outside the backend allow-list must fail")
	}
	cleanup, err := RegisterRequest(req, openai.ProviderProtocolAnthropic)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	if req.ProviderConfig.ProxyBaseURL == "" || req.ProviderConfig.ProxyNonce == "" {
		t.Fatal("RegisterRequest must populate runtime proxy fields")
	}
	noop, err := RegisterRequest(nil)
	if err != nil {
		t.Fatal(err)
	}
	noop()
}

func TestUpstreamTLSCustomCA(t *testing.T) {
	upstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("tls-ok"))
	}))
	defer upstream.Close()

	cert := upstream.Certificate()
	if cert == nil {
		t.Fatal("test TLS server has no certificate")
	}
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Raw})
	caFile := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(caFile, pemBytes, 0600); err != nil {
		t.Fatal(err)
	}
	for _, envName := range []string{"SSL_CERT_FILE", "COREMAN_CA_FILE"} {
		t.Run(envName, func(t *testing.T) {
			t.Setenv("SSL_CERT_FILE", "")
			t.Setenv("COREMAN_CA_FILE", "")
			t.Setenv(envName, caFile)

			baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
				Protocol: openai.ProviderProtocolOpenAIChat,
				BaseURL:  upstream.URL + "/v1",
				APIKey:   "sk-real",
				ModelID:  "m",
			})
			if err != nil {
				t.Fatal(err)
			}
			defer cleanup()
			req, _ := http.NewRequest(http.MethodPost, baseURL+"/chat/completions", strings.NewReader("{\"model\":\"m\"}"))
			req.Header.Set("Authorization", "Bearer "+nonce)
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, _ := io.ReadAll(resp.Body)
			if resp.StatusCode != http.StatusOK || string(body) != "tls-ok" {
				t.Fatalf("TLS upstream failed: status=%d body=%q", resp.StatusCode, body)
			}
		})
	}
}

func TestPathWhitelistRejectsArbitraryPaths(t *testing.T) {
	var hits atomic.Int32
	upstream, _ := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	for _, tc := range []struct {
		name     string
		protocol string
		allowed  []string
		denied   []string
	}{
		{"anthropic", openai.ProviderProtocolAnthropic,
			[]string{"/v1/messages", "/messages", "/v1/messages/count_tokens", "/v1/models"},
			[]string{"/v1/organizations/admins", "/v1/files", "/v1/messages/../../admin", "/", "/v1/messages/extra"}},
		{"openai_chat", openai.ProviderProtocolOpenAIChat,
			[]string{"/v1/chat/completions", "/chat/completions", "/v1/models"},
			[]string{"/v1/files", "/v1/fine_tuning/jobs", "/v1/admin/users", "/"}},
		{"openai_responses", openai.ProviderProtocolOpenAIResponses,
			[]string{"/v1/responses", "/responses", "/v1/models"},
			[]string{"/v1/vector_stores", "/v1/threads", "/v1/files", "/"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
				Protocol: tc.protocol,
				BaseURL:  upstream.URL,
				APIKey:   "sk-real",
				ModelID:  "m",
			})
			if err != nil {
				t.Fatal(err)
			}
			defer cleanup()
			before := hits.Load()
			for _, path := range tc.denied {
				req, _ := http.NewRequest(http.MethodPost, baseURL+path, strings.NewReader(`{"model":"m"}`))
				req.Header.Set("Authorization", "Bearer "+nonce)
				resp, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				resp.Body.Close()
				if resp.StatusCode != http.StatusForbidden {
					t.Fatalf("path %q status = %d, want 403", path, resp.StatusCode)
				}
			}
			if hits.Load() != before {
				t.Fatalf("denied paths reached upstream %d times", hits.Load()-before)
			}
			// Allowed paths still work (GET model list has no body).
			req, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/models", nil)
			req.Header.Set("Authorization", "Bearer "+nonce)
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("allowed GET /v1/models status = %d", resp.StatusCode)
			}
			if len(tc.allowed) == 0 || hits.Load() != before+1 {
				t.Fatalf("unexpected upstream hits = %d", hits.Load())
			}
		})
	}
}

func TestModelAllowlistValidation(t *testing.T) {
	var hits atomic.Int32
	upstream, captured := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol:      openai.ProviderProtocolAnthropic,
		BaseURL:       upstream.URL,
		APIKey:        "sk-real",
		ModelID:       "claude-sonnet-4-6",
		AllowedModels: []string{"claude-sonnet-4-6", "claude-opus-5-6"},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	post := func(body string) int {
		req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/messages", strings.NewReader(body))
		req.Header.Set("X-Api-Key", nonce)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		return resp.StatusCode
	}
	if got := post(`{"model":"claude-opus-5-6"}`); got != http.StatusOK {
		t.Fatalf("allowed model = %d", got)
	}
	if got := post(`{"model":"gpt-4o"}`); got != http.StatusForbidden {
		t.Fatalf("model outside allowlist = %d, want 403", got)
	}
	if got := post(`{"messages":[]}`); got != http.StatusBadRequest {
		t.Fatalf("missing model = %d, want 400", got)
	}
	if got := post(`not-json`); got != http.StatusBadRequest {
		t.Fatalf("malformed body = %d, want 400", got)
	}
	if hits.Load() != 1 {
		t.Fatalf("upstream hits = %d, want 1", hits.Load())
	}
	got := <-captured
	if !strings.Contains(got.body, `"claude-opus-5-6"`) {
		t.Fatalf("forwarded body = %q", got.body)
	}
}

func TestModelAllowlistDefaultsToBoundModel(t *testing.T) {
	upstream, _ := startUpstream(t, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol: openai.ProviderProtocolOpenAIResponses,
		BaseURL:  upstream.URL,
		APIKey:   "sk-real",
		ModelID:  "gpt-5.4",
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	req, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/responses", strings.NewReader(`{"model":"gpt-4o"}`))
	req.Header.Set("Authorization", "Bearer "+nonce)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("default allowlist must reject other models, got %d", resp.StatusCode)
	}
}

func TestUpstreamTLSCustomCAFromConfig(t *testing.T) {
	upstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("tls-ok"))
	}))
	defer upstream.Close()
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: upstream.Certificate().Raw})
	caFile := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(caFile, pemBytes, 0600); err != nil {
		t.Fatal(err)
	}
	baseURL, nonce, cleanup, err := Register(openai.ProviderConfig{
		Protocol: openai.ProviderProtocolOpenAIChat,
		BaseURL:  upstream.URL + "/v1",
		APIKey:   "sk-real",
		ModelID:  "m",
		CAFile:   caFile,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()
	req, _ := http.NewRequest(http.MethodPost, baseURL+"/chat/completions", strings.NewReader(`{"model":"m"}`))
	req.Header.Set("Authorization", "Bearer "+nonce)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusOK || string(body) != "tls-ok" {
		t.Fatalf("TLS upstream via ca_file failed: status=%d body=%q", resp.StatusCode, body)
	}
}
