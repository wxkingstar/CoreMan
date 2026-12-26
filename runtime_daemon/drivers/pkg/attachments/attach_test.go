package attachments

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func fileMessage(t *testing.T, name, data string) json.RawMessage {
	t.Helper()
	raw, err := json.Marshal([]map[string]any{{"type": "file_url", "file_url": map[string]string{"url": "data:text/plain;base64," + data, "filename": name}}})
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func TestFilesWithOddNamesAreSaved(t *testing.T) {
	for name, ext := range map[string]string{
		"2026." + strings.Repeat("关于调整", 80): ".txt",
		"报告v1.0/终稿":                          ".txt",
		"notes.":                             ".txt",
		"notes.md":                           ".md",
		"archive.tar.gz":                     ".gz",
	} {
		files, lost := SaveFiles(fileMessage(t, name, "aGk="), t.TempDir(), "f")
		if lost != "" || len(files) != 1 || filepath.Ext(files[0].Path) != ext {
			t.Fatalf("%q: files=%+v lost=%q", name, files, lost)
		}
		if raw, err := os.ReadFile(files[0].Path); err != nil || string(raw) != "hi" {
			t.Fatal(name, err)
		}
	}
}

func TestFileThatCannotBeSavedIsNamed(t *testing.T) {
	blocked := filepath.Join(t.TempDir(), "file")
	if err := os.WriteFile(blocked, nil, 0600); err != nil {
		t.Fatal(err)
	}
	for data, dir := range map[string]string{"***": t.TempDir(), "aGk=": blocked} {
		files, lost := SaveFiles(fileMessage(t, "plan\nB.txt", data), dir, "f")
		if len(files) != 0 || !strings.Contains(lost, "plan B.txt") || strings.Contains(lost, "\n") {
			t.Fatalf("files=%+v lost=%q", files, lost)
		}
	}
}
