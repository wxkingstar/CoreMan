package attachments

import (
	"encoding/base64"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"testing"
)

// A disk that fills up midway leaves half a file: sending the attachment again
// must store it whole, not hand out the half.
func TestHalfWrittenAttachmentIsStoredWholeNextTime(t *testing.T) {
	dir, body := t.TempDir(), strings.Repeat("x", 100_000)
	data := base64.StdEncoding.EncodeToString([]byte(body))

	var before syscall.Rlimit
	if err := syscall.Getrlimit(syscall.RLIMIT_FSIZE, &before); err != nil {
		t.Fatal(err)
	}
	signal.Ignore(syscall.SIGXFSZ)
	defer signal.Reset(syscall.SIGXFSZ)
	small := before
	small.Cur = 4096
	if err := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &small); err != nil {
		t.Fatal(err)
	}
	_, err := write(dir, "file", ".txt", data)
	if restored := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &before); restored != nil {
		t.Fatal(restored)
	}
	if err == nil {
		t.Fatal("the write was meant to fail")
	}

	path, err := write(dir, "file", ".txt", data)
	if err != nil {
		t.Fatal(err)
	}
	if stored, err := os.ReadFile(path); err != nil || string(stored) != body {
		t.Fatalf("stored %d of %d bytes, %v", len(stored), len(body), err)
	}
}
