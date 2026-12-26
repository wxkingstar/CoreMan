// Package extproxy runs one loopback-only HTTP reverse proxy shared by all
// relay drivers. Each turn registers a random route carrying the turn's real
// upstream base URL, API key and extra headers; the CLI subprocess only ever
// receives the local route URL and a random placeholder token. Requests are
// streamed through unchanged except for the replaced auth headers, so prompt
// cache / session headers, request bodies and SSE responses stay transparent.
package extproxy

import (
	"bytes"
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"strings"
	"sync"
	"time"

	"clawrelay-api/pkg/openai"
)

// ProviderConfig aliases the request-level provider configuration.
type ProviderConfig = openai.ProviderConfig

const routePrefix = "/p/"

type route struct {
	nonce  string
	cfg    openai.ProviderConfig
	client *http.Client
}

type proxy struct {
	routes  map[string]*route
	server  *http.Server
	baseURL string
	mu      sync.RWMutex
}

var (
	globalMu sync.Mutex
	global   *proxy
)

// ensureProxy lazily starts the process-wide loopback listener on 127.0.0.1:0.
func ensureProxy() (*proxy, error) {
	globalMu.Lock()
	defer globalMu.Unlock()
	if global != nil {
		return global, nil
	}
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, fmt.Errorf("extproxy: listen on loopback: %w", err)
	}
	p := &proxy{routes: make(map[string]*route), baseURL: "http://" + ln.Addr().String()}
	mux := http.NewServeMux()
	mux.HandleFunc(routePrefix, p.handle)
	p.server = &http.Server{Handler: mux, ReadHeaderTimeout: 30 * time.Second}
	go func() { _ = p.server.Serve(ln) }()
	global = p
	return p, nil
}

// Register allocates a unique /p/<turn_id> route for one turn and returns the
// loopback base URL, the placeholder token (nonce) and an idempotent cleanup
// that unregisters the route and drops idle upstream connections.
func Register(cfg openai.ProviderConfig) (localBaseURL string, nonce string, cleanup func(), err error) {
	if err := validateProxyConfig(cfg); err != nil {
		return "", "", nil, err
	}
	p, err := ensureProxy()
	if err != nil {
		return "", "", nil, err
	}
	turnID, err := randomHex(16)
	if err != nil {
		return "", "", nil, err
	}
	nonce, err = randomHex(32)
	if err != nil {
		return "", "", nil, err
	}
	rt := &route{nonce: nonce, cfg: cloneConfig(cfg), client: newHTTPClient(cfg.CAFile)}
	p.mu.Lock()
	p.routes[turnID] = rt
	p.mu.Unlock()

	baseURL := p.baseURL + routePrefix + turnID
	var once sync.Once
	cleanup = func() {
		once.Do(func() {
			p.mu.Lock()
			if p.routes[turnID] == rt {
				delete(p.routes, turnID)
			}
			p.mu.Unlock()
			rt.client.CloseIdleConnections()
		})
	}
	return baseURL, nonce, cleanup, nil
}

// RegisterRequest registers the turn's provider proxy when req carries a
// provider_config, validates the allowed protocol list, and fills the runtime
// ProxyBaseURL/ProxyNonce fields on req.ProviderConfig. A request without a
// provider_config gets a no-op cleanup and no error. If the request was already
// registered (shared retry/fork builders use the same request) it is a no-op.
func RegisterRequest(req *openai.ChatCompletionRequest, allowedProtocols ...string) (func(), error) {
	if req == nil || req.ProviderConfig == nil {
		return func() {}, nil
	}
	cfg := req.ProviderConfig
	if cfg.ProxyBaseURL != "" && cfg.ProxyNonce != "" {
		return func() {}, nil
	}
	if err := validateProxyConfig(*cfg); err != nil {
		return nil, err
	}
	if strings.TrimSpace(cfg.APIKey) == "" {
		return nil, errors.New("provider_config.api_key is required")
	}
	if strings.TrimSpace(cfg.ModelID) == "" {
		return nil, errors.New("provider_config.model_id is required")
	}
	if len(allowedProtocols) > 0 && !protocolAllowed(cfg.Protocol, allowedProtocols) {
		return nil, fmt.Errorf("provider_config.protocol %q is not supported by this backend", cfg.Protocol)
	}
	localBaseURL, nonce, cleanup, err := Register(*cfg)
	if err != nil {
		return nil, err
	}
	cfg.ProxyBaseURL = localBaseURL
	cfg.ProxyNonce = nonce
	return cleanup, nil
}

func validateProxyConfig(cfg openai.ProviderConfig) error {
	raw := strings.TrimSpace(cfg.BaseURL)
	if raw == "" {
		return errors.New("provider_config.base_url is required")
	}
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") {
		return errors.New("provider_config.base_url must be an http(s) URL")
	}
	switch cfg.Protocol {
	case openai.ProviderProtocolAnthropic, openai.ProviderProtocolOpenAIResponses, openai.ProviderProtocolOpenAIChat:
	default:
		return fmt.Errorf("provider_config.protocol %q is not supported", cfg.Protocol)
	}
	for name, value := range cfg.ExtraHeaders {
		if strings.TrimSpace(name) == "" || strings.ContainsAny(name, "\r\n:") {
			return errors.New("provider_config.extra_headers contains an invalid header name")
		}
		if strings.ContainsAny(value, "\r\n") {
			return fmt.Errorf("provider_config.extra_headers contains an invalid value for %q", name)
		}
	}
	return nil
}

func protocolAllowed(protocol string, allowed []string) bool {
	for _, p := range allowed {
		if protocol == p {
			return true
		}
	}
	return false
}

func cloneConfig(cfg openai.ProviderConfig) openai.ProviderConfig {
	out := cfg
	out.BaseURL = strings.TrimSpace(out.BaseURL)
	out.ProxyBaseURL, out.ProxyNonce = "", ""
	if len(cfg.ExtraHeaders) > 0 {
		out.ExtraHeaders = make(map[string]string, len(cfg.ExtraHeaders))
		for k, v := range cfg.ExtraHeaders {
			out.ExtraHeaders[k] = v
		}
	}
	return out
}

func randomHex(n int) (string, error) {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("extproxy: random: %w", err)
	}
	return hex.EncodeToString(buf), nil
}

func (p *proxy) lookupTurn(turnID string) *route {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.routes[turnID]
}

func (p *proxy) handle(w http.ResponseWriter, r *http.Request) {
	turnID, suffix, ok := splitTurnPath(r.URL.Path)
	if !ok {
		writeProxyError(w, http.StatusNotFound, "not_found", "unknown provider proxy route")
		return
	}
	rt := p.lookupTurn(turnID)
	if rt == nil {
		writeProxyError(w, http.StatusNotFound, "not_found", "unknown provider proxy route")
		return
	}
	if !authorized(r, rt.nonce) {
		writeProxyError(w, http.StatusUnauthorized, "authentication_error", "invalid provider proxy token")
		return
	}

	suffix, ok = allowedProviderPath(rt.cfg.Protocol, suffix)
	if !ok {
		writeProxyError(w, http.StatusForbidden, "permission_error", "path is not allowed for this provider protocol")
		return
	}
	body, err := validatedRequestBody(rt.cfg, suffix, r)
	if err != nil {
		status := http.StatusBadRequest
		errType := "invalid_request_error"
		if errors.Is(err, errModelNotAllowed) {
			status = http.StatusForbidden
			errType = "permission_error"
		}
		writeProxyError(w, status, errType, err.Error())
		return
	}

	target, err := buildTargetURL(rt.cfg.BaseURL, suffix, r.URL.RawQuery)
	if err != nil {
		writeProxyError(w, http.StatusBadGateway, "proxy_error", "invalid upstream provider address")
		return
	}

	outReq, err := http.NewRequestWithContext(r.Context(), r.Method, target.String(), bytes.NewReader(body))
	if err != nil {
		writeProxyError(w, http.StatusBadGateway, "proxy_error", "could not build upstream request")
		return
	}
	outReq.ContentLength = int64(len(body))
	copyRequestHeaders(outReq.Header, r.Header)
	applyAuthHeaders(outReq.Header, rt.cfg, r.Header)

	resp, err := rt.client.Do(outReq)
	if err != nil {
		if r.Context().Err() != nil {
			return
		}
		writeProxyError(w, http.StatusBadGateway, "proxy_error", "upstream provider request failed")
		return
	}
	defer resp.Body.Close()

	copyResponseHeaders(w.Header(), resp.Header)
	w.WriteHeader(resp.StatusCode)
	flushStreaming(w, resp.Body)
}

func splitTurnPath(path string) (turnID, suffix string, ok bool) {
	if !strings.HasPrefix(path, routePrefix) {
		return "", "", false
	}
	rest := strings.TrimPrefix(path, routePrefix)
	if rest == "" {
		return "", "", false
	}
	if i := strings.IndexByte(rest, '/'); i >= 0 {
		return rest[:i], rest[i:], true
	}
	return rest, "", true
}

// allowedProviderPath restricts the paths a CLI may reach through a turn's
// route to the inference API of the configured wire protocol. Normalizes a
// trailing slash and rejects traversal or any other path (including arbitrary
// host/admin endpoints that share the provider's base URL).
func allowedProviderPath(protocol, suffix string) (string, bool) {
	if suffix == "" || !strings.HasPrefix(suffix, "/") {
		return "", false
	}
	if strings.Contains(suffix, "..") || path.Clean(suffix) != strings.TrimSuffix(suffix, "/") {
		return "", false
	}
	clean := strings.TrimSuffix(suffix, "/")
	if clean == "" {
		return "", false
	}
	var allowed map[string]bool
	switch protocol {
	case openai.ProviderProtocolAnthropic:
		allowed = map[string]bool{
			"/messages": true, "/v1/messages": true,
			"/messages/count_tokens": true, "/v1/messages/count_tokens": true,
			"/models": true, "/v1/models": true,
		}
	case openai.ProviderProtocolOpenAIResponses:
		allowed = map[string]bool{
			"/responses": true, "/v1/responses": true,
			"/models": true, "/v1/models": true,
		}
	case openai.ProviderProtocolOpenAIChat:
		allowed = map[string]bool{
			"/chat/completions": true, "/v1/chat/completions": true,
			"/models": true, "/v1/models": true,
		}
	default:
		return "", false
	}
	if !allowed[clean] {
		return "", false
	}
	return clean, true
}

var errModelNotAllowed = errors.New("request model is not allowed for this provider binding")

// modelFromBody extracts the model field from an inference request body.
func modelFromBody(body []byte) (string, error) {
	var payload struct {
		Model string `json:"model"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return "", errors.New("request body must be valid JSON")
	}
	model := strings.TrimSpace(payload.Model)
	if model == "" {
		return "", errors.New("request body must name a model")
	}
	return model, nil
}

// validatedRequestBody enforces the binding's model allowlist on the request
// body before it reaches the upstream provider, so a CLI cannot bypass
// allowed_models by asking for a different model with the same credential.
// Returns the full body to forward.
func validatedRequestBody(cfg openai.ProviderConfig, suffix string, r *http.Request) ([]byte, error) {
	if r.Method == http.MethodGet || suffix == "/models" || suffix == "/v1/models" {
		if r.Body == nil {
			return nil, nil
		}
		return io.ReadAll(io.LimitReader(r.Body, 64*1024*1024))
	}
	if r.Body == nil {
		return nil, errors.New("request body is required")
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 64*1024*1024+1))
	if err != nil {
		return nil, errors.New("could not read request body")
	}
	if len(body) > 64*1024*1024 {
		return nil, errors.New("request body is too large")
	}
	model, err := modelFromBody(body)
	if err != nil {
		return nil, err
	}
	if !modelAllowed(cfg, model) {
		return nil, fmt.Errorf("%w: %q", errModelNotAllowed, model)
	}
	return body, nil
}

func modelAllowed(cfg openai.ProviderConfig, model string) bool {
	allowed := cfg.AllowedModels
	if len(allowed) == 0 {
		if cfg.ModelID == "" {
			return false
		}
		allowed = []string{cfg.ModelID}
	}
	for _, candidate := range allowed {
		if candidate == model {
			return true
		}
	}
	return false
}

func authorized(r *http.Request, nonce string) bool {
	if v := strings.TrimSpace(r.Header.Get("X-Api-Key")); v != "" && subtle.ConstantTimeCompare([]byte(v), []byte(nonce)) == 1 {
		return true
	}
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if fields := strings.Fields(auth); len(fields) == 2 && strings.EqualFold(fields[0], "Bearer") {
		if subtle.ConstantTimeCompare([]byte(fields[1]), []byte(nonce)) == 1 {
			return true
		}
	}
	return false
}

// buildTargetURL joins cfg.BaseURL with the path suffix the CLI requested.
// Trailing slashes on BaseURL are trimmed and a duplicated /v1 segment is
// collapsed when both sides carry one. Non-/v1 upstream paths (for example
// /api/paas/v4 or /api/v3) are passed through untouched.
func buildTargetURL(rawBase, suffix, rawQuery string) (*url.URL, error) {
	base, err := url.Parse(strings.TrimSpace(rawBase))
	if err != nil || base.Host == "" || (base.Scheme != "http" && base.Scheme != "https") {
		return nil, errors.New("invalid base URL")
	}
	basePath := strings.TrimRight(base.Path, "/")
	s := suffix
	if s == "/" {
		s = ""
	}
	if s != "" && !strings.HasPrefix(s, "/") {
		s = "/" + s
	}
	baseHasV1 := basePath == "/v1" || strings.HasSuffix(basePath, "/v1")
	suffixHasV1 := s == "/v1" || strings.HasPrefix(s, "/v1/")
	if baseHasV1 && suffixHasV1 {
		s = strings.TrimPrefix(s, "/v1")
	}
	targetPath := basePath + s
	if targetPath == "" {
		targetPath = "/"
	}
	target := *base
	target.Path = targetPath
	target.RawPath = ""
	switch {
	case base.RawQuery != "" && rawQuery != "":
		target.RawQuery = base.RawQuery + "&" + rawQuery
	case rawQuery != "":
		target.RawQuery = rawQuery
	default:
		target.RawQuery = base.RawQuery
	}
	return &target, nil
}

var hopByHopHeaders = map[string]bool{
	"Connection":          true,
	"Keep-Alive":          true,
	"Proxy-Authenticate":  true,
	"Proxy-Authorization": true,
	"Proxy-Connection":    true,
	"Te":                  true,
	"Trailer":             true,
	"Transfer-Encoding":   true,
	"Upgrade":             true,
}

func isHopByHop(header string) bool {
	return hopByHopHeaders[http.CanonicalHeaderKey(header)]
}

// copyRequestHeaders forwards every non-auth, non-hop-by-hop header so Prompt
// Cache, beta flags, session ids and content headers stay intact.
func copyRequestHeaders(dst, src http.Header) {
	connectionScoped := connectionTokens(src.Get("Connection"))
	for key, values := range src {
		canonical := http.CanonicalHeaderKey(key)
		switch canonical {
		case "Host", "Content-Length", "Authorization", "X-Api-Key":
			continue
		}
		if isHopByHop(canonical) || connectionScoped[http.CanonicalHeaderKey(canonical)] {
			continue
		}
		for _, value := range values {
			dst.Add(canonical, value)
		}
	}
}

// copyResponseHeaders forwards upstream headers except hop-by-hop ones.
func copyResponseHeaders(dst, src http.Header) {
	connectionScoped := connectionTokens(src.Get("Connection"))
	for key, values := range src {
		canonical := http.CanonicalHeaderKey(key)
		if isHopByHop(canonical) || connectionScoped[http.CanonicalHeaderKey(canonical)] {
			continue
		}
		for _, value := range values {
			dst.Add(canonical, value)
		}
	}
}

func connectionTokens(connection string) map[string]bool {
	out := map[string]bool{}
	for _, token := range strings.Split(connection, ",") {
		token = strings.TrimSpace(token)
		if token != "" {
			out[http.CanonicalHeaderKey(token)] = true
		}
	}
	return out
}

// applyAuthHeaders replaces the CLI's placeholder token with the real upstream
// credential and injects the provider's extra headers. Anthropic-compatible
// gateways receive both x-api-key and Authorization because Claude Code and
// the Anthropic SDK choose different headers.
func applyAuthHeaders(h http.Header, cfg openai.ProviderConfig, src http.Header) {
	hadBearer := strings.TrimSpace(src.Get("Authorization")) != ""
	hadXAPIKey := strings.TrimSpace(src.Get("X-Api-Key")) != ""
	h.Del("Authorization")
	h.Del("X-Api-Key")
	if cfg.APIKey != "" {
		switch cfg.Protocol {
		case openai.ProviderProtocolAnthropic:
			// Replace whichever header the CLI used; both are safe when the
			// client sent both.
			if hadXAPIKey || !hadBearer {
				h.Set("X-Api-Key", cfg.APIKey)
			}
			if hadBearer {
				h.Set("Authorization", "Bearer "+cfg.APIKey)
			}
		default:
			h.Set("Authorization", "Bearer "+cfg.APIKey)
		}
	}
	for key, value := range cfg.ExtraHeaders {
		h.Set(key, value)
	}
}

// flushStreaming copies the upstream body chunk by chunk and flushes each
// chunk so SSE frames reach the CLI immediately.
func flushStreaming(w http.ResponseWriter, body io.Reader) {
	flusher, _ := w.(http.Flusher)
	if flusher != nil {
		flusher.Flush()
	}
	buf := make([]byte, 32*1024)
	for {
		n, err := body.Read(buf)
		if n > 0 {
			if _, werr := w.Write(buf[:n]); werr != nil {
				return
			}
			if flusher != nil {
				flusher.Flush()
			}
		}
		if err != nil {
			return
		}
	}
}

func writeProxyError(w http.ResponseWriter, status int, errType, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"error": map[string]any{
			"message": message,
			"type":    errType,
			"code":    status,
		},
	})
}

// newHTTPClient builds an upstream client that honors the node's outbound
// proxy variables and system / SSL_CERT_FILE trust roots. Automatic gzip is
// disabled so requests and compressed responses pass through untouched.
func newHTTPClient(caFile string) *http.Client {
	transport := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           (&net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          100,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   15 * time.Second,
		ExpectContinueTimeout: time.Second,
		DisableCompression:    true,
	}
	if roots := rootCertPool(caFile); roots != nil {
		transport.TLSClientConfig = &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}
	}
	return &http.Client{
		Transport: transport,
		// Never follow upstream redirects: a cross-origin 30x would replay
		// the injected real API key / extra headers to another host.
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

func rootCertPool(caFile string) *x509.CertPool {
	pool, err := x509.SystemCertPool()
	if err != nil {
		pool = nil
	}
	var paths []string
	if caFile = strings.TrimSpace(caFile); caFile != "" {
		paths = append(paths, caFile)
	}
	for _, env := range []string{"SSL_CERT_FILE", "COREMAN_CA_FILE"} {
		if value := strings.TrimSpace(os.Getenv(env)); value != "" {
			paths = append(paths, value)
		}
	}
	for _, path := range paths {
		data, readErr := os.ReadFile(path)
		if readErr != nil {
			continue
		}
		if pool == nil {
			pool = x509.NewCertPool()
		}
		pool.AppendCertsFromPEM(data)
	}
	return pool
}
