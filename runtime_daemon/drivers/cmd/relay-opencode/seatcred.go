package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// opencode 2.x stores credentials in opencode.db, next to the sessions, and a
// stored credential wins over OPENCODE_API_KEY. It copies a legacy auth.json
// from its data directory into the database, so pointing XDG_DATA_HOME at a
// seat (as for 1.x) would add every seat's key to the shared database
// (verified on 2.4.0). Instead the seat's key, still kept in the seat's
// auth.json where the node agent writes it, is imported into the database
// under a label derived from the key, and that credential is switched to:
// `opencode auth import` takes [{"id","integrationID","label","active","value":
// {"type":"key","key"}}] and skips an ID it already has; `opencode auth switch
// opencode-go <id>` makes it the active one for every later run. A new key gets
// a new label, so a key changed on the same seat is imported afresh.

const goIntegration = "opencode-go"

// seatAuthFile is the auth.json holding the current seat's key: the seat's
// directory, or the default data directory for the default seat.
func seatAuthFile() string {
	if seat := os.Getenv(seatHomeEnv); seat != "" {
		return filepath.Join(seat, "opencode", "auth.json")
	}
	return filepath.Join(defaultDataDir(), "auth.json")
}

// seatKey reads the OpenCode Go key from an auth.json; "" when there is none.
func seatKey(path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	var auth map[string]struct {
		Key string `json:"key"`
	}
	if json.Unmarshal(data, &auth) != nil {
		return ""
	}
	return strings.TrimSpace(auth[goIntegration].Key)
}

// seatCredentialID is the database ID for a key: stable per key, never the
// key itself, and shaped like opencode's own IDs (cred_ + 26 characters).
func seatCredentialID(key string) string {
	sum := sha256.Sum256([]byte(key))
	return "cred_coreman" + hex.EncodeToString(sum[:])[:19]
}

var seatSync struct {
	sync.Mutex
	path string
	mod  time.Time
	size int64
}

// ensureSeatCredential makes the current seat's key the active OpenCode Go
// credential (2.x only). It runs the CLI only when the seat's auth.json is new
// or changed since the last success, so most turns pay one stat. A seat
// without a key (for example a node signed in by hand with `opencode auth
// login`) is left as it is.
func ensureSeatCredential() {
	if !v2() {
		return
	}
	path := seatAuthFile()
	info, err := os.Stat(path)
	if err != nil {
		return
	}
	seatSync.Lock()
	defer seatSync.Unlock()
	if seatSync.path == path && seatSync.mod.Equal(info.ModTime()) && seatSync.size == info.Size() {
		return
	}
	key := seatKey(path)
	if key == "" {
		return
	}
	id := seatCredentialID(key)
	if !storedCredential(id) && !importCredential(id, key) {
		return
	}
	if _, ok := runCLI("", time.Minute, "auth", "switch", goIntegration, id, "--standalone"); !ok {
		return
	}
	log.Printf("opencode: seat credential %s is active", id)
	seatSync.path, seatSync.mod, seatSync.size = path, info.ModTime(), info.Size()
}

// storedCredential reports whether the database already has this credential.
func storedCredential(id string) bool {
	out, ok := runCLI("", time.Minute, "auth", "list", "--format", "json", "--standalone")
	if !ok {
		return false
	}
	var integrations []struct {
		ID          string `json:"id"`
		Connections []struct {
			Type string `json:"type"`
			ID   string `json:"id"`
		} `json:"connections"`
	}
	start := strings.Index("\n"+out, "\n[") // the JSON array starts a line
	if start < 0 || json.Unmarshal([]byte(out[start:]), &integrations) != nil {
		return false
	}
	for _, integration := range integrations {
		if integration.ID != goIntegration {
			continue
		}
		for _, c := range integration.Connections {
			if c.Type == "credential" && c.ID == id {
				return true
			}
		}
	}
	return false
}

// importCredential writes the key to a private temporary file for `opencode
// auth import` and removes it right after.
func importCredential(id, key string) bool {
	dir, err := os.MkdirTemp("", "relay-opencode-cred-")
	if err != nil {
		return false
	}
	defer os.RemoveAll(dir)
	payload, _ := json.Marshal([]map[string]any{{
		"id":            id,
		"integrationID": goIntegration,
		"label":         "CoreMan " + id[len("cred_coreman"):],
		"active":        true, // required; 2.x rejects the import without it
		"value":         map[string]string{"type": "key", "key": key},
	}})
	path := filepath.Join(dir, "credential.json")
	if err := os.WriteFile(path, payload, 0600); err != nil {
		return false
	}
	_, ok := runCLI("", time.Minute, "auth", "import", path, "--standalone")
	return ok
}
