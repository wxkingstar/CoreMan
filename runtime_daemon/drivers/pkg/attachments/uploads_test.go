package attachments

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func exists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func TestPrepareUploadsKeepsRecentAndDropsExpired(t *testing.T) {
	work := t.TempDir()
	root := filepath.Join(work, uploadsDir)
	put := func(session, name string, age time.Duration) string {
		path := filepath.Join(root, session, name)
		if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("x"), 0600); err != nil {
			t.Fatal(err)
		}
		stamp := time.Now().Add(-age)
		if err := os.Chtimes(path, stamp, stamp); err != nil {
			t.Fatal(err)
		}
		return path
	}
	recent := put("a", "recent.jpg", uploadRetention-time.Hour)
	expired := put("a", "expired.jpg", uploadRetention+time.Hour)
	gone := put("b", "expired.jpg", uploadRetention+time.Hour)

	PrepareUploads(work)
	if !exists(recent) || exists(expired) || exists(gone) {
		t.Fatalf("recent=%v expired=%v gone=%v", exists(recent), exists(expired), exists(gone))
	}
	if data, _ := os.ReadFile(filepath.Join(root, ".gitignore")); string(data) != "*\n" {
		t.Fatalf(".gitignore = %q", data)
	}

	// An empty session directory goes once it has been unused as long.
	if !exists(filepath.Dir(gone)) {
		t.Fatal("a directory touched just now stays")
	}
	old := time.Now().Add(-uploadRetention - time.Hour)
	if err := os.Chtimes(filepath.Dir(gone), old, old); err != nil {
		t.Fatal(err)
	}
	PrepareUploads(work)
	if exists(filepath.Dir(gone)) || !exists(recent) {
		t.Fatal("only the empty, unused session directory is removed")
	}
}

func TestResentAttachmentIsKeptLonger(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "s1")
	content := json.RawMessage(`[{"type":"image_url","image_url":{"url":"data:image/png;base64,eA=="}}]`)
	saved, _ := ExtractAndSave(content, dir, "img", "file")
	path := saved[0].Path
	old := time.Now().Add(-uploadRetention - time.Hour)
	if err := os.Chtimes(path, old, old); err != nil {
		t.Fatal(err)
	}
	saved, _ = ExtractAndSave(content, dir, "img", "file")
	if again := saved[0].Path; again != path {
		t.Fatalf("path = %s, want %s", again, path)
	}
	if info, err := os.Stat(path); err != nil || time.Since(info.ModTime()) > time.Minute {
		t.Fatalf("mtime not refreshed: %v %v", info, err)
	}
}
