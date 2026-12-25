package main

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"clawrelay-api/pkg/openai"
)

// Tests run against 1.x unless they ask for 2.x: the recorded frames and fake
// CLIs of the older tests are 1.x.
func TestMain(m *testing.M) {
	if fakeOpencodeMain() {
		return
	}
	detectGeneration = func() int { return 1 }
	os.Exit(m.Run())
}

func useGeneration(t *testing.T, major int) {
	t.Helper()
	old := detectGeneration
	reset := func() {
		generation.Lock()
		generation.value, generation.at = 0, time.Time{}
		generation.Unlock()
	}
	detectGeneration = func() int { return major }
	reset()
	t.Cleanup(func() { detectGeneration = old; reset() })
}

func needSQLite(t *testing.T) {
	t.Helper()
	if err := exec.Command("python3", "-I", "-S", "-c", "import sqlite3").Run(); err != nil {
		t.Skip("Python 3 with SQLite is unavailable")
	}
}

func seedDB(t *testing.T, db, script string) {
	t.Helper()
	seed := "import sqlite3, sys\nwith sqlite3.connect(sys.argv[1]) as conn:\n    conn.executescript(\"\"\"" + script + "\"\"\")\n"
	if output, err := exec.Command("python3", "-I", "-S", "-c", seed, db).CombinedOutput(); err != nil {
		t.Fatalf("seed failed: %v %s", err, output)
	}
}

func TestGenerationDetection(t *testing.T) {
	for _, tc := range []struct{ detected, want int }{{1, 1}, {2, 2}, {3, 2}, {0, 2}} {
		useGeneration(t, tc.detected)
		if got := cliGeneration(); got != tc.want {
			t.Fatalf("detected %d: got %d", tc.detected, got)
		}
	}
	// A failed check keeps what was known.
	useGeneration(t, 1)
	cliGeneration()
	generation.Lock()
	generation.at = time.Now().Add(-2 * generationTTL)
	generation.Unlock()
	detectGeneration = func() int { return 0 }
	if got := cliGeneration(); got != 1 {
		t.Fatalf("got %d after a failed check", got)
	}
	if cliVersion.FindStringSubmatch("opencode v2.4.0")[1] != "2" || cliVersion.FindStringSubmatch("1.19.5\n")[1] != "1" {
		t.Fatal("version output not parsed")
	}
}

func TestV2BuildInput(t *testing.T) {
	useGeneration(t, 2)
	req := &openai.ChatCompletionRequest{Effort: "high", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	in := buildInput(req, "opencode/opencode-go/glm-5.3", "ses_a", "", "")
	got := strings.Join(in.Args, " ")
	if got != "run --standalone --format json --auto --session ses_a --model opencode-go/glm-5.3#high" {
		t.Fatalf("args=%q", got)
	}
	if strings.Join(in.withoutVariant().Args, " ") != "run --standalone --format json --auto --session ses_a --model opencode-go/glm-5.3" {
		t.Fatalf("without variant=%q", in.withoutVariant().Args)
	}
	if in.Variant != "high" || in.withoutVariant().Variant != "" {
		t.Fatal("variant bookkeeping")
	}

	useGeneration(t, 1)
	in = buildInput(req, "opencode/opencode-go/glm-5.3", "", "", "")
	if got := strings.Join(in.Args, " "); got != "run --format json --print-logs --log-level WARN --model opencode-go/glm-5.3 --variant high" {
		t.Fatalf("1.x args=%q", got)
	}
}

func TestV2ConfigTurnsOffAutomations(t *testing.T) {
	req := &openai.ChatCompletionRequest{}
	useGeneration(t, 2)
	if cfg, _ := buildTurnConfig(req, ""); !strings.Contains(cfg, `"automations":false`) {
		t.Fatal(cfg)
	}
	useGeneration(t, 1)
	if cfg, _ := buildTurnConfig(req, ""); strings.Contains(cfg, "automations") {
		t.Fatal(cfg)
	}
}

func TestV2SeatKeepsDefaultDataDirectory(t *testing.T) {
	useGeneration(t, 2)
	t.Setenv(seatHomeEnv, "/seats/abc")
	t.Setenv("XDG_DATA_HOME", "/data")
	env := strings.Join(cleanEnv(nil), "\n")
	if strings.Contains(env, "XDG_DATA_HOME=/seats") || strings.Contains(env, "OPENCODE_DB=") || strings.Contains(env, seatHomeEnv+"=") {
		t.Fatal(env)
	}
}

// 2.x error event, verified on 2.4.0.
func TestV2FlatErrorEventFailsTurn(t *testing.T) {
	fakeOpencode(t, `/bin/cat >/dev/null
echo '{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}'
echo '{"type":"error","sessionID":"ses_a","error":{"type":"provider.auth","message":"Invalid credential","status":401}}'
exit 1
`)
	withSessionState(t)
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), opencodeInput{}, "r", 1, "m", false, "", nil, "s", nil)
	if body := rec.Body.String(); !strings.Contains(body, "[opencode error] Invalid credential") || !strings.Contains(body, `"finish_reason":"error"`) {
		t.Fatal(body)
	}
}

const variantFake = `echo "$@" >> "$(dirname "$0")/calls.txt"
/bin/cat >/dev/null
case "$*" in *'#'*)
  echo '{"type":"error","sessionID":"ses_a","error":{"type":"provider.no-route","message":"Variant unavailable for opencode-go/m: max"}}'
  exit 1;;
esac
echo '{"type":"step_start","sessionID":"ses_a","part":{"type":"step-start"}}'
echo '{"type":"text","sessionID":"ses_a","part":{"type":"text","text":"done on default"}}'
echo '{"type":"step_finish","sessionID":"ses_a","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`

func TestV2UnknownVariantRunsOnDefault(t *testing.T) {
	useGeneration(t, 2)
	req := &openai.ChatCompletionRequest{Effort: "max", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	for _, stream := range []bool{true, false} {
		dir := fakeOpencode(t, variantFake)
		withSessionState(t)
		in := buildInput(req, "opencode/opencode-go/m", "", "", "")
		rec := httptest.NewRecorder()
		if stream {
			handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), in, "r", 1, "m", false, "", nil, "s", nil)
		} else {
			handleNonStreamResponse(rec, httptest.NewRequest("POST", "/", nil), in, "r", 1, "m", "", nil, "s", nil)
		}
		body := rec.Body.String()
		if !strings.Contains(body, "done on default") || strings.Contains(body, "Variant unavailable") {
			t.Fatalf("stream=%v: %s", stream, body)
		}
		calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
		lines := strings.Split(strings.TrimSpace(string(calls)), "\n")
		if len(lines) != 2 || !strings.Contains(lines[0], "opencode-go/m#max") || strings.Contains(lines[1], "#") {
			t.Fatalf("stream=%v calls=%q", stream, calls)
		}
	}
}

func TestV2SessionGoneReadsTheDatabase(t *testing.T) {
	needSQLite(t)
	useGeneration(t, 2)
	db := filepath.Join(t.TempDir(), "opencode.db")
	t.Setenv("OPENCODE_DB", db)
	t.Setenv(seatHomeEnv, "")
	if sessionGone("ses_a") {
		t.Fatal("a missing database must keep the resume")
	}
	seedDB(t, db, `CREATE TABLE session_v2 (id TEXT PRIMARY KEY); INSERT INTO session_v2 VALUES ('ses_a');`)
	if sessionGone("ses_a") || !sessionGone("ses_b") {
		t.Fatal("session_v2 lookup")
	}
	useGeneration(t, 1)
	if sessionGone("ses_b") {
		t.Fatal("1.x reports a missing session itself")
	}
}

func TestV2ObservedModelReadsSessionMessages(t *testing.T) {
	needSQLite(t)
	db := filepath.Join(t.TempDir(), "opencode.db")
	t.Setenv("OPENCODE_DB", db)
	t.Setenv(seatHomeEnv, "")
	seedDB(t, db, `
      CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, data TEXT);
      INSERT INTO session_message VALUES
        ('msg_a', 'ses_a', 'assistant', '{"model":{"id":"glm-5.3-flash","providerID":"opencode-go","variant":"default"}}'),
        ('msg_b', 'ses_a', 'user', '{"model":{"id":"requested","providerID":"opencode-go"}}');`)
	for _, tc := range []struct{ session, message, want string }{
		{"ses_a", "msg_a", "opencode-go/glm-5.3-flash"}, {"ses_b", "msg_a", ""}, {"ses_a", "msg_b", ""},
	} {
		if got := observedModel(context.Background(), tc.session, tc.message); got != tc.want {
			t.Fatalf("%s/%s: got %q, want %q", tc.session, tc.message, got, tc.want)
		}
	}
}

func TestV2GoneSessionRebuildsBeforeRunning(t *testing.T) {
	useGeneration(t, 2)
	dir := fakeOpencode(t, `[ "$1" = serve ] && FAKE_OPENCODE_DIR="$(dirname "$0")" exec "`+os.Args[0]+`" "$@"
echo "$@" >> "$(dirname "$0")/calls.txt"
/bin/cat >/dev/null
echo '{"type":"step_start","sessionID":"ses_new","part":{"type":"step-start"}}'
echo '{"type":"text","sessionID":"ses_new","part":{"type":"text","text":"fresh"}}'
echo '{"type":"step_finish","sessionID":"ses_new","part":{"reason":"stop","tokens":{"input":1,"output":1,"cache":{}}}}'
`)
	withSessionState(t)
	if err := bindings.Set("client", "ses_dead"); err != nil {
		t.Fatal(err)
	}
	req := &openai.ChatCompletionRequest{SessionID: "client", Messages: []openai.ChatMessage{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	in := buildInput(req, "m", "ses_dead", "", "")
	in.Gone = true
	rec := httptest.NewRecorder()
	handleStreamResponse(rec, httptest.NewRequest("POST", "/", nil), in, "r", 1, "m", false, "", nil, "client", newRebuildFresh(bindings, req, "m", "", ""))
	body := rec.Body.String()
	if !strings.Contains(body, "之前的会话记录已不存在") || !strings.Contains(body, "fresh") {
		t.Fatal(body)
	}
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	if strings.Contains(string(calls), "ses_dead") || bindings.Get("client") != "ses_new" {
		t.Fatalf("calls=%q binding=%q", calls, bindings.Get("client"))
	}
}

func TestV2CarriedSessionReplacesTheLocalCopy(t *testing.T) {
	useGeneration(t, 2)
	dir := fakeOpencode(t, `echo "$@" >> "$(dirname "$0")/calls.txt"
if [ "$1 $2" = "session import" ] && [ ! -f "$(dirname "$0")/deleted" ]; then echo "Session already exists"; fi
if [ "$1 $2" = "session delete" ]; then touch "$(dirname "$0")/deleted"; fi
`)
	session := t.TempDir()
	carried := filepath.Join(session, carriedFile)
	write := func(id string) {
		if err := os.WriteFile(carried, []byte(`{"info":{"id":"`+id+`","title":"x"},"messages":[{"info":{"id":"m"}}]}`), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("ses_b")
	importCarried(session, "", "ses_b")
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	want := "session import " + carried + " --standalone\nsession delete ses_b --standalone\nsession import " + carried + " --standalone"
	if strings.TrimSpace(string(calls)) != want {
		t.Fatalf("calls=%q", calls)
	}
	if _, err := os.Stat(carried); !os.IsNotExist(err) {
		t.Fatal("carried file must be removed")
	}

	// An export of another session never deletes the bound one.
	os.Remove(filepath.Join(dir, "calls.txt"))
	os.Remove(filepath.Join(dir, "deleted"))
	write("ses_other")
	importCarried(session, "", "ses_b")
	calls, _ = os.ReadFile(filepath.Join(dir, "calls.txt"))
	if strings.Contains(string(calls), "delete") {
		t.Fatalf("calls=%q", calls)
	}
}

func TestExportedSessionID(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x.json")
	for body, want := range map[string]string{
		`{"info":{"id":"ses_a"},"messages":[]}`: "ses_a",
		`{"messages":[],"info":{"id":"ses_a"}}`: "",
		`[]`:                                    "",
		`{"info":"x"}`:                          "",
	} {
		os.WriteFile(path, []byte(body), 0600)
		if got := exportedSessionID(path); got != want {
			t.Fatalf("%s: got %q", body, got)
		}
	}
}

func TestV2SeatCredentialImportedAndSwitched(t *testing.T) {
	useGeneration(t, 2)
	dir := fakeOpencode(t, `echo "$@" >> "$(dirname "$0")/calls.txt"
case "$1 $2" in
  "auth list") echo 'level=INFO noise'; echo '[{"id":"opencode-go","connections":[{"type":"credential","id":"cred_other","label":"API key"}]},{"id":"openai","connections":[{"type":"env","name":"OPENAI_API_KEY"}]}]';;
  "auth import") cat "$3" > "$(dirname "$0")/imported.json";;
esac
`)
	seat := t.TempDir()
	t.Setenv(seatHomeEnv, seat)
	seatSync.Lock()
	seatSync.path = ""
	seatSync.Unlock()
	auth := filepath.Join(seat, "opencode", "auth.json")
	os.MkdirAll(filepath.Dir(auth), 0700)
	if err := os.WriteFile(auth, []byte(`{"opencode-go":{"type":"api","key":"sk-test-seat"},"other":{"type":"api","key":"x"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	id := seatCredentialID("sk-test-seat")
	if !strings.HasPrefix(id, "cred_coreman") || len(id) != len("cred_")+26 || strings.Contains(id, "sk-test") {
		t.Fatalf("id=%q", id)
	}
	ensureSeatCredential()
	ensureSeatCredential() // unchanged auth.json: no CLI call
	calls, _ := os.ReadFile(filepath.Join(dir, "calls.txt"))
	lines := strings.Split(strings.TrimSpace(string(calls)), "\n")
	if len(lines) != 3 || lines[0] != "auth list --format json --standalone" || !strings.HasPrefix(lines[1], "auth import ") || lines[2] != "auth switch opencode-go "+id+" --standalone" {
		t.Fatalf("calls=%q", calls)
	}
	var imported []map[string]any
	data, _ := os.ReadFile(filepath.Join(dir, "imported.json"))
	if json.Unmarshal(data, &imported) != nil || len(imported) != 1 || imported[0]["id"] != id || imported[0]["integrationID"] != "opencode-go" ||
		imported[0]["active"] != true || imported[0]["value"].(map[string]any)["key"] != "sk-test-seat" {
		t.Fatalf("imported=%s", data)
	}
	if _, err := os.Stat(strings.TrimPrefix(lines[1], "auth import ")); !os.IsNotExist(err) {
		t.Fatal("the key file must not outlive the import")
	}

	// A key the database already has is only switched to; 1.x is left alone.
	os.Remove(filepath.Join(dir, "calls.txt"))
	os.WriteFile(auth, []byte(`{"opencode-go":{"type":"api","key":"sk-test-seat-2"}}`), 0600)
	id2 := seatCredentialID("sk-test-seat-2")
	fakeOpencode(t, `echo "$@" >> "`+dir+`/calls.txt"
[ "$1 $2" = "auth list" ] && echo '[{"id":"opencode-go","connections":[{"type":"credential","id":"`+id2+`"}]}]'
`)
	ensureSeatCredential()
	calls, _ = os.ReadFile(filepath.Join(dir, "calls.txt"))
	if strings.Contains(string(calls), "auth import") || !strings.Contains(string(calls), "auth switch opencode-go "+id2) {
		t.Fatalf("calls=%q", calls)
	}
	useGeneration(t, 1)
	os.Remove(filepath.Join(dir, "calls.txt"))
	os.WriteFile(auth, []byte(`{"opencode-go":{"type":"api","key":"sk-test-seat-3"}}`), 0600)
	ensureSeatCredential()
	if _, err := os.Stat(filepath.Join(dir, "calls.txt")); !os.IsNotExist(err) {
		t.Fatal("1.x reads the seat's auth.json itself")
	}
}

func TestSetDirAlsoSetsPWD(t *testing.T) {
	cmd := exec.Command("opencode")
	cmd.Env = []string{"PWD=/elsewhere", "A=1"}
	setDir(cmd, "/work/bot")
	if cmd.Dir != "/work/bot" || strings.Join(cmd.Env, " ") != "A=1 PWD=/work/bot" {
		t.Fatalf("dir=%q env=%q", cmd.Dir, cmd.Env)
	}
	setDir(cmd, "")
	if cmd.Dir != "/work/bot" {
		t.Fatal("an empty dir changes nothing")
	}
}
