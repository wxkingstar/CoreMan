package proc

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

// A message that arrives while the driver shuts down must not start a CLI:
// nothing would be left to stop it.
func TestNoCLIStartsOnceShutdownBegan(t *testing.T) {
	t.Cleanup(func() {
		children.Lock()
		children.stopping = false
		children.Unlock()
	})
	Shutdown(time.Second)

	ran := filepath.Join(t.TempDir(), "ran")
	cmd := exec.Command("/bin/sh", "-c", `echo x > "$0"`, ran)
	SetNewProcessGroup(cmd)
	if err := Start(cmd); err == nil {
		_ = Wait(cmd)
		t.Fatal("a CLI started during shutdown")
	}
	if cmd.Process != nil {
		t.Fatalf("process %d exists although the start was refused", cmd.Process.Pid)
	}
	if _, err := os.Stat(ran); err == nil {
		t.Fatal("the refused CLI ran")
	}
}
