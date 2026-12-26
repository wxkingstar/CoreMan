package main

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestSilentStartFailsTheTurnInTime(t *testing.T) {
	oldInit, oldStart := initTimeout, startTimeout
	initTimeout, startTimeout = 2*time.Second, 2*time.Second
	t.Cleanup(func() { initTimeout, startTimeout = oldInit, oldStart })
	for method, silent := range map[string]string{
		"initialize":   `*'"method":"initialize"'*) ;;`,
		"thread/start": `*'"method":"thread/start"'*) ;;`,
		"turn/start":   `*'"method":"turn/start"'*) ;;`,
	} {
		t.Run(method, func(t *testing.T) {
			withSessionState(t)
			dir := fakeCodex(t, strings.Replace(appServerStub("", ""), `case "$line" in`, `case "$line" in
`+silent, 1))
			body := streamInTime(t, buildCodexInput(appRequest("s"), "gpt", "", ""), dir, "s")
			if !strings.Contains(body, "[codex error]") || strings.Count(body, "did not answer "+method+" within") != 1 {
				t.Fatal(body)
			}
		})
	}
}

func TestZeroOutputFailureShowsTheReason(t *testing.T) {
	const reason = "Not logged in. Run codex login."
	for name, input := range map[string]codexInput{"app-server": buildCodexInput(appRequest("s"), "gpt", "", ""), "exec": {}} {
		t.Run(name, func(t *testing.T) {
			withSessionState(t)
			dir := fakeCodex(t, "read -r line\necho 'Error: "+reason+"' >&2\nexit 1\n")
			if body := streamInTime(t, input, dir, "s"); !strings.Contains(body, "exit status 1") || strings.Count(body, reason) != 1 {
				t.Fatal(body)
			}
		})
	}
}

// The child ends its stdout first and explains itself after that.
func TestAppServerExitCarriesItsReason(t *testing.T) {
	dir := fakeCodex(t, `read -r line
echo '{"id":1,"result":{}}'
exec >&-
while read -r line; do :; done
echo 'cannot read the thread' >&2
exit 1
`)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if _, err := forkViaAppServer(ctx, "t", dir, true); err == nil || !strings.Contains(err.Error(), "cannot read the thread") {
		t.Fatal(err)
	}
}
