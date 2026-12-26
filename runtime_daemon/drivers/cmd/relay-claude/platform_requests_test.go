package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"clawrelay-api/pkg/openai"
	"clawrelay-api/pkg/sessions"
)

// testdata/platform_requests.json holds the request bodies as the platform and
// the node daemon send them; tests/unit/test_driver_request_fields.py keeps it
// equal to what they really build. A field whose name differs here is not an
// error at runtime: the driver would act as if it was not sent.
func platformRequests(t *testing.T) map[string]json.RawMessage {
	t.Helper()
	data, err := os.ReadFile("testdata/platform_requests.json")
	if err != nil {
		t.Fatal(err)
	}
	var requests map[string]json.RawMessage
	if err := json.Unmarshal(data, &requests); err != nil {
		t.Fatal(err)
	}
	return requests
}

func TestDriverKnowsEveryFieldThePlatformSends(t *testing.T) {
	requests := platformRequests(t)
	if len(requests) == 0 {
		t.Fatal("no platform requests")
	}
	for name, raw := range requests {
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		var req openai.ChatCompletionRequest
		if err := decoder.Decode(&req); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// platformLaunch is how the fake claude was started, once per launch.
type platformLaunch struct {
	args []string
	env  string
	cwd  string
}

// value returns the argument after flag.
func (l platformLaunch) value(flag string) string {
	if i := slices.Index(l.args, flag); i >= 0 && i+1 < len(l.args) {
		return l.args[i+1]
	}
	return ""
}

// sendPlatformRequest answers one platform request with a claude that knows no
// session yet, in a working directory that exists here.
func sendPlatformRequest(t *testing.T, name, workingDir string) (rec *httptest.ResponseRecorder, launches []platformLaunch, stdin string) {
	t.Helper()
	out := t.TempDir()
	t.Setenv("OUT", out)
	writeFakeClaude(t, `[ "$1" = --version ] && exit 1
n=1
while [ -e "$OUT/args.$n" ]; do n=$((n+1)); done
for arg in "$@"; do printf '%s\n' "$arg"; done > "$OUT/args.$n"
env > "$OUT/env.$n"
pwd > "$OUT/cwd.$n"
case "$*" in
*--resume*) echo "No conversation found with session ID: x" >&2; exit 1 ;;
esac
IFS= read -r line
printf '%s' "$line" > "$OUT/stdin"
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"OK"}]}}'
echo '{"type":"result","subtype":"success","result":"OK"}'`)
	sessionStore = sessions.New(t.TempDir())
	var body map[string]any
	if err := json.Unmarshal(platformRequests(t)[name], &body); err != nil {
		t.Fatal(err)
	}
	body["working_dir"] = workingDir
	raw, _ := json.Marshal(body)
	rec = httptest.NewRecorder()
	chatCompletionsHandler(rec, httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(raw)))

	read := func(name string) string {
		data, _ := os.ReadFile(filepath.Join(out, name))
		return strings.TrimSpace(string(data))
	}
	for _, n := range []string{"1", "2", "3"} {
		if args := read("args." + n); args != "" {
			launches = append(launches, platformLaunch{strings.Split(args, "\n"), "\n" + read("env."+n) + "\n", read("cwd." + n)})
		}
	}
	return rec, launches, read("stdin")
}

// A topic's first turn: the group session it should continue is unknown here,
// so claude is started a second time for a new session.
func TestPlatformTurnReachesClaude(t *testing.T) {
	workingDir, _ := filepath.EvalSymlinks(t.TempDir())
	rec, launches, stdin := sendPlatformRequest(t, "turn", workingDir)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "OK") || len(launches) != 2 {
		t.Fatalf("status %d after %d launch(es):\n%s", rec.Code, len(launches), rec.Body.String())
	}
	if fork := launches[0]; fork.value("--resume") != "group-session" || fork.value("--session-id") != "topic-session" {
		t.Errorf("first launch does not continue the group session: %q", fork.args)
	}
	turn := launches[1]
	for flag, want := range map[string]string{
		"--session-id":           "topic-session",
		"--model":                "claude-opus-5-6",
		"--max-turns":            "37",
		"--effort":               "high",
		"--settings":             `{"autoMemoryDirectory": "/node/memory"}`,
		"--append-system-prompt": "Follow the team rules.",
	} {
		if got := turn.value(flag); got != want {
			t.Errorf("%s = %q, want %q", flag, got, want)
		}
	}
	if turn.cwd != workingDir {
		t.Errorf("started in %q, want %q", turn.cwd, workingDir)
	}
	// The second one stands for live_deadline.
	for _, want := range []string{"\nCOREMAN_BOT_KEY=demo-bot\n", "\nCLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="} {
		if !strings.Contains(turn.env, want) {
			t.Errorf("environment without %q", strings.TrimSpace(want))
		}
	}
	for _, want := range []string{"Summarise the report.", "[File: ", "- Carried over from the group chat."} {
		if !strings.Contains(stdin, want) {
			t.Errorf("message without %q: %s", want, stdin)
		}
	}
}

// A message for a running background process carries no credentials: without
// that process the platform is told so, and no new one starts.
func TestPlatformJoinNeverStartsClaude(t *testing.T) {
	rec, launches, _ := sendPlatformRequest(t, "joined", t.TempDir())
	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), `"not_live"`) || len(launches) != 0 {
		t.Fatalf("status %d after %d launch(es): %s", rec.Code, len(launches), rec.Body.String())
	}
}

func TestPlatformAssistantTurnIsRestricted(t *testing.T) {
	_, launches, _ := sendPlatformRequest(t, "assistant", t.TempDir())
	if len(launches) != 2 {
		t.Fatalf("%d launch(es), want a resume and a new session", len(launches))
	}
	turn := launches[1]
	if !hasArg(turn.args, "--strict-mcp-config") || turn.value("--setting-sources") != "user" || !strings.HasPrefix(turn.value("--disallowedTools"), "WebSearch,WebFetch,") || turn.value("--max-turns") != "37" {
		t.Fatalf("args = %q", turn.args)
	}
}

func TestPlatformHealthProbeReachesClaude(t *testing.T) {
	rec, launches, _ := sendPlatformRequest(t, "health_probe", t.TempDir())
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "application/json" || len(launches) != 1 {
		t.Fatalf("status %d after %d launch(es): %s", rec.Code, len(launches), rec.Body.String())
	}
	if probe := launches[0]; probe.value("--permission-mode") != "plan" || probe.value("--max-turns") != "1" || hasArg(probe.args, "--session-id") {
		t.Fatalf("args = %q", probe.args)
	}
}
