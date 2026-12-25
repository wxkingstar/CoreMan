package main

import (
	"context"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// A session's app-server is kept for a while after its turn, so that the next
// message is answered sooner. It must never use one turn's credentials in
// another, so a kept process
//   - serves only its own session and the same person, model, tools and
//     permissions (turnScope); anything else gets a new process;
//   - is kept only after a turn that ended cleanly (appRun.release): on
//     codex-cli 0.180.0 a subagent goes on with the credentials it was started
//     with, and a turn still running holds on to its own;
//   - has the thread unsubscribed, because app-server applies the
//     configuration given with thread/resume only to a thread it loads anew. It
//     answers the same when it does not, so drive also waits for its word that
//     the thread was unloaded.
//
// The process holds the thread's writer lock: no other codex process can resume
// the thread until it is gone.
const (
	maxWarm       = 10
	maxWarmTurns  = 40
	maxWarmRSS    = 2 << 30
	minFreeMemory = 4 << 30
	warmSweep     = 30 * time.Second
	settleTimeout = 2 * time.Second
)

type warmProc struct {
	proc     *appProc
	session  string
	thread   string
	scope    string
	rollout  string // the thread's record as the process left it
	lastUsed time.Time
}

var (
	warmMu sync.Mutex
	// warmProcs is ordered from the longest unused to the latest.
	warmProcs []*warmProc
	// warmIdle is how long a process is kept; 0 closes every one after its turn.
	warmIdle time.Duration
	// Swapped out in tests.
	groupMemory     = groupRSS
	availableMemory = systemAvailable
	trimAfterTurn   = func() { go trimWarm() }
)

// takeWarm hands out the process kept for a session if it can serve this turn.
// One that cannot is closed first: it would lock the turn out of the thread.
func takeWarm(turn *appTurn, workingDir string) *appProc {
	w := removeWarm(func(w *warmProc) bool { return w.session == turn.SessionID })
	if w == nil {
		return nil
	}
	reason := ""
	w.proc.mu.Lock()
	switch {
	case w.proc.foreign:
		reason = "unexpected activity"
	case w.scope != turn.Scope:
		reason = "different person, model or permissions"
	case w.thread != turn.ThreadID:
		reason = "different thread"
	case w.proc.stamp != processStamp(workingDir):
		reason = "codex, its login or the working directory changed"
	case w.rollout != fileStamp(rolloutPath(w.thread)):
		reason = "thread changed elsewhere"
	}
	w.proc.mu.Unlock()
	if reason == "" {
		log.Printf("[CODEX KEEP] reused session_id=%s idle=%s turns=%d", w.session, time.Since(w.lastUsed).Round(time.Second), w.proc.turns)
		return w.proc
	}
	w.close(reason)
	return nil
}

// keepWarm puts a turn's process aside for the session's next one. false leaves
// it to the caller to close.
func keepWarm(p *appProc, run *appRun, turn *appTurn) bool {
	p.turns++
	warmMu.Lock()
	enabled := warmIdle > 0
	warmMu.Unlock()
	if !enabled || turn.SessionID == "" || turn.Scope == "" || p.turns >= maxWarmTurns || !run.release() {
		return false
	}
	if err := p.settle(run.thread); err != nil {
		log.Printf("[CODEX KEEP] not kept session_id=%s: %v", turn.SessionID, err)
		return false
	}
	w := &warmProc{
		proc: p, session: turn.SessionID, thread: run.thread, scope: turn.Scope,
		rollout: fileStamp(rolloutPath(run.thread)), lastUsed: time.Now(),
	}
	if w.rollout == "" {
		return false
	}
	warmMu.Lock()
	p.mu.Lock()
	ok := warmIdle > 0 && !p.foreign && !p.stopping
	if ok {
		p.run = nil
		warmProcs = append(warmProcs, w)
	}
	p.mu.Unlock()
	warmMu.Unlock()
	if ok {
		trimAfterTurn()
	}
	return ok
}

// settle checks that no command outlived the turn, and unsubscribes from the
// thread so that the next resume loads it anew.
func (p *appProc) settle(thread string) error {
	ctx, cancel := context.WithTimeout(context.Background(), settleTimeout)
	defer cancel()
	raw, err := p.call(ctx, "thread/backgroundTerminals/list", map[string]string{"threadId": thread})
	if err != nil {
		return err
	}
	if !noTerminals.Match(raw) {
		return fmt.Errorf("a command is still running")
	}
	p.mu.Lock()
	p.unloaded = false // from here on it can only mean this turn's configuration
	p.mu.Unlock()
	_, err = p.call(ctx, "thread/unsubscribe", map[string]string{"threadId": thread})
	return err
}

var noTerminals = regexp.MustCompile(`"data":\s*\[\s*\]`)

// removeWarm takes the first match out of the kept processes.
func removeWarm(match func(*warmProc) bool) *warmProc {
	warmMu.Lock()
	defer warmMu.Unlock()
	for i, w := range warmProcs {
		if match(w) {
			warmProcs = append(warmProcs[:i:i], warmProcs[i+1:]...)
			return w
		}
	}
	return nil
}

func (w *warmProc) close(reason string) {
	log.Printf("[CODEX KEEP] closing session_id=%s: %s", w.session, reason)
	w.proc.close()
}

// closeWarmThread frees a thread for another codex process.
func closeWarmThread(threadID, reason string) {
	if w := removeWarm(func(w *warmProc) bool { return w.thread == threadID }); w != nil {
		w.close(reason)
	}
}

// stopKeeping closes every kept process and keeps none from now on.
func stopKeeping() {
	warmMu.Lock()
	warmIdle = 0
	all := warmProcs
	warmProcs = nil
	warmMu.Unlock()
	for _, w := range all {
		go w.close("this driver takes no more turns")
	}
}

// startKeeping keeps processes for idle after their turn.
func startKeeping(idle time.Duration) {
	warmMu.Lock()
	warmIdle = idle
	warmMu.Unlock()
	if idle <= 0 {
		return
	}
	go func() {
		for range time.Tick(warmSweep) {
			trimWarm()
		}
	}()
}

// trimWarm closes the processes that are over a limit.
func trimWarm() {
	warmMu.Lock()
	all, idle := append([]*warmProc(nil), warmProcs...), warmIdle
	warmMu.Unlock()
	if len(all) == 0 {
		return
	}
	memory := groupMemory()
	drop := func(target *warmProc, reason string) {
		// It may have been handed out since.
		if w := removeWarm(func(w *warmProc) bool { return w == target }); w != nil {
			w.close(reason)
		}
	}
	left := all[:0:0]
	for _, w := range all {
		rss, known := memory[w.proc.cmd.Process.Pid]
		switch {
		case time.Since(w.lastUsed) >= idle:
			drop(w, "idle")
		case !known:
			drop(w, "exited, or its memory is unknown")
		case rss > maxWarmRSS:
			drop(w, fmt.Sprintf("uses %d MB", rss>>20))
		default:
			left = append(left, w)
		}
	}
	for len(left) > maxWarm {
		drop(left[0], "too many kept")
		left = left[1:]
	}
	for len(left) > 0 {
		free, known := availableMemory()
		if !known || free >= minFreeMemory {
			return
		}
		drop(left[0], fmt.Sprintf("only %d MB of memory available", free>>20))
		left = left[1:]
	}
}

// processStamp covers what app-server reads once and then keeps: its own
// binary, the login, and the directory it was started in. config.toml, rules and
// skills are read again with every thread/resume.
func processStamp(workingDir string) string {
	binary, _ := exec.LookPath("codex")
	if real, err := filepath.EvalSymlinks(binary); err == nil {
		binary = real
	}
	dir := ""
	if info, err := os.Stat(workingDir); err == nil {
		if stat, ok := info.Sys().(*syscall.Stat_t); ok {
			dir = fmt.Sprint(stat.Dev, "/", stat.Ino)
		}
	}
	return strings.Join([]string{fileStamp(binary), fileStamp(filepath.Join(codexHome(), "auth.json")), dir}, "|")
}

// fileStamp changes whenever the file does; "" when it is not there.
func fileStamp(path string) string {
	info, err := os.Stat(path)
	if err != nil {
		return ""
	}
	inode := uint64(0)
	if stat, ok := info.Sys().(*syscall.Stat_t); ok {
		inode = uint64(stat.Ino)
	}
	return fmt.Sprint(path, ":", inode, ":", info.Size(), ":", info.ModTime().UnixNano())
}

// groupRSS sums the resident memory of every process group, by group id. A kept
// process leads its own group.
func groupRSS() map[int]int64 {
	out, err := exec.Command("ps", "-axo", "pgid=,rss=").Output()
	if err != nil {
		log.Printf("[CODEX KEEP] ps failed: %v", err)
	}
	groups := map[int]int64{}
	for _, line := range strings.Split(string(out), "\n") {
		var pgid int
		var kilobytes int64
		if n, _ := fmt.Sscan(line, &pgid, &kilobytes); n == 2 {
			groups[pgid] += kilobytes << 10
		}
	}
	return groups
}

var (
	memAvailable = regexp.MustCompile(`(?m)^MemAvailable:\s+(\d+) kB`)
	vmPageSize   = regexp.MustCompile(`page size of (\d+) bytes`)
	vmFreePages  = regexp.MustCompile(`(?m)^Pages (?:free|inactive|speculative):\s+(\d+)\.`)
)

// systemAvailable is the memory the node can still hand out.
func systemAvailable() (int64, bool) {
	if data, err := os.ReadFile("/proc/meminfo"); err == nil {
		m := memAvailable.FindSubmatch(data)
		if m == nil {
			return 0, false
		}
		kilobytes, err := strconv.ParseInt(string(m[1]), 10, 64)
		return kilobytes << 10, err == nil
	}
	out, err := exec.Command("vm_stat").Output()
	size := vmPageSize.FindSubmatch(out)
	if err != nil || size == nil {
		return 0, false
	}
	page, _ := strconv.ParseInt(string(size[1]), 10, 64)
	var pages int64
	for _, m := range vmFreePages.FindAllSubmatch(out, -1) {
		n, _ := strconv.ParseInt(string(m[1]), 10, 64)
		pages += n
	}
	return pages * page, pages > 0
}
