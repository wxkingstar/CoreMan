package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// vmStat is what vm_stat prints on a Mac: only the free, inactive and
// speculative pages can still be handed out.
func vmStat(pageSize, free, inactive, speculative int) string {
	return fmt.Sprintf(`Mach Virtual Memory Statistics: (page size of %d bytes)
Pages free:                         %12d.
Pages active:                            2077088.
Pages inactive:                     %12d.
Pages speculative:                  %12d.
Pages throttled:                               0.
Pages wired down:                         755767.
Pages purgeable:                           27013.
"Translation faults":                 9042563178.
Pages copy-on-write:                   290182544.
File-backed pages:                       1220450.
Anonymous pages:                         2932602.
Pages stored in compressor:              4211066.
Pages occupied by compressor:            1204771.
Swapouts:                                      0.
`, pageSize, free, inactive, speculative)
}

// CI only has /proc/meminfo, so what is looked for in a Mac's output is checked
// here on its text, on every platform.
func TestMemoryFiguresFoundInEachPlatformsOutput(t *testing.T) {
	mac := []byte(vmStat(16384, 12857, 2073920, 2044))
	if size := vmPageSize.FindSubmatch(mac); size == nil || string(size[1]) != "16384" {
		t.Errorf("page size = %q", size)
	}
	var pages []string
	for _, m := range vmFreePages.FindAllSubmatch(mac, -1) {
		pages = append(pages, string(m[1]))
	}
	if got := strings.Join(pages, " "); got != "12857 2073920 2044" {
		t.Errorf("pages = %s", got)
	}

	linux := []byte("MemTotal:       32614444 kB\nMemFree:          731120 kB\nMemAvailable:   21405332 kB\nBuffers:          402116 kB\n")
	if m := memAvailable.FindSubmatch(linux); m == nil || string(m[1]) != "21405332" {
		t.Errorf("MemAvailable = %q", m)
	}
}

func TestMacGivesUpKeptProcessesWhenMemoryRunsLow(t *testing.T) {
	if _, err := os.Stat("/proc/meminfo"); err == nil {
		t.Skip("vm_stat is only asked where there is no /proc/meminfo")
	}
	// The bench swaps the reading out; keep the one the driver really uses.
	reading := availableMemory
	b := newWarmBench(t, reloaded, answerOn("fresh-thread", "ok"))
	for _, c := range []struct {
		name, output string
		exit         int
		free         int64
		known        bool
		kept         string
	}{
		// 262144 pages of 16 KB are exactly the 4 GB to be left free.
		{"just enough", vmStat(16384, 100000, 100000, 62144), 0, 4 << 30, true, "s0 s1"},
		{"one page short", vmStat(16384, 100000, 100000, 62143), 0, 4<<30 - 16384, true, ""},
		{"enough in small pages", vmStat(4096, 400000, 600000, 48576), 0, 4 << 30, true, "s0 s1"},
		{"short in small pages", vmStat(4096, 100000, 100000, 62144), 0, 1 << 30, true, ""},
		// Not knowing is no reason to give anything up.
		{"no page size", strings.Replace(vmStat(16384, 1, 1, 1), "page size of", "pages:", 1), 0, 0, false, "s0 s1"},
		{"no page counts", "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n", 0, 0, false, "s0 s1"},
		{"vm_stat failed", vmStat(16384, 1, 1, 1), 1, 0, false, "s0 s1"},
	} {
		t.Run(c.name, func(t *testing.T) {
			output := filepath.Join(t.TempDir(), "vm_stat.txt")
			b.write(output, c.output)
			script := fmt.Sprintf("#!/bin/sh\n/bin/cat '%s'\nexit %d\n", output, c.exit)
			// b.dir is all there is on PATH.
			if err := os.WriteFile(filepath.Join(b.dir, "vm_stat"), []byte(script), 0700); err != nil {
				t.Fatal(err)
			}
			if free, known := reading(); free != c.free || known != c.known {
				t.Errorf("available = %d %v, want %d %v", free, known, c.free, c.known)
			}
			availableMemory = func() (int64, bool) { return 64 << 30, true }
			b.fill(2)
			availableMemory = reading
			trimWarm()
			if got := sessionsKept(); got != c.kept {
				t.Errorf("kept %q, want %q", got, c.kept)
			}
		})
	}
}
