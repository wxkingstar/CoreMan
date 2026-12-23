package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func resetModels(t *testing.T) {
	t.Helper()
	clear := func() { modelCache.at, modelCache.models = time.Time{}, nil }
	clear()
	t.Cleanup(clear)
}

func TestListModelsReportsSignedInPlans(t *testing.T) {
	for name, tc := range map[string]struct{ out, want string }{
		"google only": {"opencode/big-pickle\ngoogle-ai-plan/b\ngoogle-ai-plan/a", "opencode/google-ai-plan/a,opencode/google-ai-plan/b"},
		"go only":     {"opencode/big-pickle\nopencode-go/x", "opencode/opencode-go/x"},
		"both":        {"opencode-go/x\ngoogle-ai-plan/a", "opencode/google-ai-plan/a,opencode/opencode-go/x"},
		"no plan":     {"opencode/big-pickle", strings.Join(fallbackModels, ",")},
	} {
		t.Run(name, func(t *testing.T) {
			for _, major := range []int{1, 2} {
				useGeneration(t, major)
				resetModels(t)
				dir := fakeOpencode(t, "echo \"$@\" > \"$(dirname \"$0\")/args.txt\"\ncat <<'OUT'\n"+tc.out+"\nOUT\n")
				if got := strings.Join(listModels(), ","); got != tc.want {
					t.Fatalf("v%d models=%s", major, got)
				}
				args, _ := os.ReadFile(filepath.Join(dir, "args.txt"))
				want := map[int]string{1: "models", 2: "models --standalone"}[major]
				if strings.TrimSpace(string(args)) != want {
					t.Fatalf("v%d args=%q", major, args)
				}
			}
		})
	}
}

func TestListModelsKeepsLastKnownOnFailure(t *testing.T) {
	useGeneration(t, 2)
	resetModels(t)
	fakeOpencode(t, "exit 1\n")
	if got := listModels(); strings.Join(got, ",") != strings.Join(fallbackModels, ",") {
		t.Fatalf("nothing known yet: %v", got)
	}
	modelCache.models = []string{"opencode/google-ai-plan/a"}
	modelCache.at = time.Now().Add(-time.Hour)
	if got := listModels(); len(got) != 1 || got[0] != "opencode/google-ai-plan/a" {
		t.Fatalf("models=%v", got)
	}
}
