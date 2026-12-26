package attachments

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// One attachment that cannot be stored does not take the others with it, and
// no path is handed out for it.
func TestUnsavableAttachmentLeavesTheOthers(t *testing.T) {
	image := map[string]any{"type": "image_url", "image_url": map[string]string{"url": "data:image/png;base64,eA=="}}
	file := func(name, data string) map[string]any {
		return map[string]any{"type": "file_url", "file_url": map[string]string{"url": "data:text/plain;base64," + data, "filename": name}}
	}
	for name, broken := range map[string]map[string]any{
		"damaged encoding": file("damaged.txt", "***"),
		// The name on disk is longer than the file system takes.
		"disk refuses the file": file("notes."+strings.Repeat("x", 300), "b25l"),
	} {
		t.Run(name, func(t *testing.T) {
			content, err := json.Marshal([]any{image, broken, file("kept.txt", "a2VwdA==")})
			if err != nil {
				t.Fatal(err)
			}
			dir := filepath.Join(t.TempDir(), "files")
			saved, lost := ExtractAndSave(content, dir, "img", "file")
			if len(saved) != 2 || !saved[0].IsImage || saved[1].IsImage {
				t.Fatalf("saved = %+v, want the image and the intact file", saved)
			}
			if lost == "" {
				t.Fatal("nothing says an attachment was lost")
			}
			if data, err := os.ReadFile(saved[1].Path); err != nil || string(data) != "kept" {
				t.Fatalf("intact file = %q, %v", data, err)
			}
			if onDisk, _ := os.ReadDir(dir); len(onDisk) != 2 {
				t.Fatalf("%d file(s) on disk, want 2", len(onDisk))
			}
			if files, _ := SaveFiles(content, dir, "file"); len(files) != 1 || files[0].Path != saved[1].Path {
				t.Fatalf("files only = %+v", files)
			}
		})
	}
}
