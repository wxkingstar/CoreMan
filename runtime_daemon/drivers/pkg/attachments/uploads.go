package attachments

import (
	"os"
	"path/filepath"
	"time"
)

// uploadsDir is the staging root inside a bot's working directory; each
// session has its own subdirectory.
const uploadsDir = ".relay_uploads"

// uploadRetention is how long a staged attachment stays readable after it was
// last sent.
const uploadRetention = 7 * 24 * time.Hour

// PrepareUploads readies the staging root of a working directory for a turn:
// it git-ignores the root and removes attachments older than uploadRetention.
// A turn's own files stay behind when it ends: the CLI remembers their paths,
// and a later turn of the conversation may go back to the original file.
func PrepareUploads(workingDir string) {
	root := filepath.Join(workingDir, uploadsDir)
	if err := os.MkdirAll(root, 0755); err != nil {
		return
	}
	_ = os.WriteFile(filepath.Join(root, ".gitignore"), []byte("*\n"), 0644)
	sweepUploads(root, time.Now().Add(-uploadRetention))
}

// sweepUploads removes files last modified before cutoff from the session
// directories under root, and session directories left empty since then.
func sweepUploads(root string, cutoff time.Time) {
	sessions, err := os.ReadDir(root)
	if err != nil {
		return
	}
	for _, session := range sessions {
		if !session.IsDir() {
			continue
		}
		dir := filepath.Join(root, session.Name())
		// Read before removing files, which updates it: a directory another
		// turn is about to write to is never removed.
		info, err := session.Info()
		if err != nil {
			continue
		}
		files, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, file := range files {
			if fi, err := file.Info(); err == nil && !fi.IsDir() && fi.ModTime().Before(cutoff) {
				_ = os.Remove(filepath.Join(dir, file.Name()))
			}
		}
		if info.ModTime().Before(cutoff) {
			_ = os.Remove(dir) // fails while anything is left inside
		}
	}
}
