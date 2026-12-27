package attachments

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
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
		"damaged encoding":      file("damaged.txt", "***"),
		"disk refuses the file": file("notes.txt", "b25l"),
	} {
		t.Run(name, func(t *testing.T) {
			content, err := json.Marshal([]any{image, broken, file("kept.txt", "a2VwdA==")})
			if err != nil {
				t.Fatal(err)
			}
			dir := filepath.Join(t.TempDir(), "files")
			// Where the broken file would go is a link to nowhere: writing fails.
			sum := sha256.Sum256([]byte("b25l"))
			blocked := filepath.Join(dir, "file-"+hex.EncodeToString(sum[:8])+".txt")
			if err := errors.Join(os.Mkdir(dir, 0755), os.Symlink(filepath.Join(dir, "gone", "x"), blocked)); err != nil {
				t.Fatal(err)
			}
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
			if onDisk, _ := os.ReadDir(dir); len(onDisk) != 3 {
				t.Fatalf("%d file(s) on disk, want 2 and the link", len(onDisk))
			}
			if files, _ := SaveFiles(content, dir, "file"); len(files) != 1 || files[0].Path != saved[1].Path {
				t.Fatalf("files only = %+v", files)
			}
		})
	}
}
