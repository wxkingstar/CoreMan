package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var observedModelID = regexp.MustCompile(`^[a-zA-Z0-9._:/-]{1,150}$`)

// The JSON CLI emits text parts with messageID, but omits the assistant message
// itself. Read only the model identifiers of that exact message and session:
// 2.x keeps messages in session_message (data.model.{providerID,id}), 1.x in
// message (data.{providerID,modelID}). Python is already required by the
// runtime installer. Standalone drivers without Python/SQLite leave the
// observation empty.
const lookupModel = `
import sqlite3
import sys
from pathlib import Path

db, session, message = sys.argv[1:]
with sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True, timeout=0.2) as connection:
    row = None
    for query in (
        """SELECT json_extract(data, '$.model.providerID'), json_extract(data, '$.model.id')
           FROM session_message WHERE id = ? AND session_id = ? AND type = 'assistant'""",
        """SELECT json_extract(data, '$.providerID'), json_extract(data, '$.modelID')
           FROM message WHERE id = ? AND session_id = ? AND json_extract(data, '$.role') = 'assistant'""",
    ):
        try:
            row = connection.execute(query, (message, session)).fetchone()
        except sqlite3.OperationalError:
            continue
        if row:
            break
    if row and all(isinstance(x, str) and 0 < len(x) <= 150 for x in row):
        print("/".join(row))
`

// lookupSession prints "missing" only when 2.x's session table is readable and
// has no such session; anything else (1.x, no database, locked) prints nothing.
const lookupSession = `
import sqlite3
import sys
from pathlib import Path

db, session = sys.argv[1:]
with sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True, timeout=1) as connection:
    if connection.execute("SELECT 1 FROM session_v2 WHERE id = ?", (session,)).fetchone() is None:
        print("missing")
`

// sessionDB is the database holding the sessions: OPENCODE_DB when the node
// sets it, else the default data directory (a 1.x seat moves XDG_DATA_HOME
// only for the child, see cleanEnv).
func sessionDB() string {
	path := os.Getenv("OPENCODE_DB")
	if path == "" || os.Getenv(seatHomeEnv) != "" {
		path = filepath.Join(defaultDataDir(), "opencode.db")
	}
	if !filepath.IsAbs(path) {
		return ""
	}
	return path
}

func querySessionDB(ctx context.Context, timeout time.Duration, script string, args ...string) string {
	path := sessionDB()
	if path == "" {
		return ""
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	output, err := exec.CommandContext(ctx, "python3", append([]string{"-I", "-S", "-c", script, path}, args...)...).Output()
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(output))
}

func observedModel(ctx context.Context, sessionID, messageID string) string {
	if sessionID == "" || messageID == "" {
		return ""
	}
	model := querySessionDB(ctx, time.Second, lookupModel, sessionID, messageID)
	if !observedModelID.MatchString(model) {
		return ""
	}
	return model
}

// sessionGone reports a 2.x session that is certainly not in the database.
// 2.x `run --session <id>` would quietly create an empty session under that ID
// (verified on 2.4.0), so a resume checks first. 1.x fails such a run itself
// (canRebuildStaleSession), and an unreadable database keeps the resume.
func sessionGone(session string) bool {
	if session == "" || !v2() {
		return false
	}
	return querySessionDB(context.Background(), 3*time.Second, lookupSession, session) == "missing"
}
