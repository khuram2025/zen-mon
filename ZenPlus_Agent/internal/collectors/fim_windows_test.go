//go:build windows

package collectors

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"zenplus-agent/internal/config"
)

// drainUntil drains the watcher until want reports true or 5 s pass.
func drainUntil(w *dirWatcher, want func(paths, rescan []string) bool) bool {
	var paths, rescan []string
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		p, r := w.Drain()
		paths, rescan = append(paths, p...), append(rescan, r...)
		if want(paths, rescan) {
			return true
		}
	}
	return false
}

func hasPath(paths []string, p string) bool {
	return slices.ContainsFunc(paths, func(x string) bool { return strings.EqualFold(x, p) })
}

// Codex's Server 2025 finding: a deletion right after Watch (the restart
// rescan) was missed because the first request was not armed yet. Watch now
// returns only once it is, so a change made immediately afterwards is seen.
func TestDirWatcherIsArmedWhenWatchReturns(t *testing.T) {
	dir := t.TempDir()
	for i := 0; i < 20; i++ {
		victim := filepath.Join(dir, "victim.aspx")
		if err := os.WriteFile(victim, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		w := &dirWatcher{}
		w.Watch([]config.FileIntegrityPath{{Path: dir, Recursive: true}})
		if len(w.watches) != 1 {
			t.Fatalf("folder not watched: %+v", w.failed)
		}
		if err := os.Remove(victim); err != nil { // no pause
			t.Fatal(err)
		}
		if !drainUntil(w, func(p, _ []string) bool { return hasPath(p, victim) }) {
			w.Close()
			t.Fatalf("run %d: the deletion right after Watch was not reported", i)
		}
		w.Close()
	}
}

func TestDirWatcherRecoversAFolderThatWentAway(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "site")
	if err := os.Mkdir(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	w := &dirWatcher{}
	defer w.Close()
	w.Watch([]config.FileIntegrityPath{{Path: dir, Recursive: true}})
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}
	if !drainUntil(w, func(_, r []string) bool { return hasPath(r, dir) }) {
		t.Fatal("a removed folder must ask for a rescan")
	}
	// The failed watch released its handle, so the folder can be made again,
	// and the next Drain arms it again with a rescan.
	if err := os.Mkdir(dir, 0o755); err != nil {
		t.Fatalf("the folder could not be recreated (handle kept open?): %v", err)
	}
	if !drainUntil(w, func(_, r []string) bool { return hasPath(r, dir) }) {
		t.Fatal("a folder armed again must be rescanned")
	}
	file := filepath.Join(dir, "new.aspx")
	if err := os.WriteFile(file, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !drainUntil(w, func(p, _ []string) bool { return hasPath(p, file) }) {
		t.Fatal("changes after the watch was re-armed must be reported")
	}
}

func TestDirWatcherCloseStopsEveryWatch(t *testing.T) {
	dirs := []config.FileIntegrityPath{{Path: t.TempDir(), Recursive: true}, {Path: t.TempDir()}}
	w := &dirWatcher{}
	w.Watch(dirs)
	done := make(chan struct{})
	go func() { w.Close(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Close did not return")
	}
	for _, d := range dirs {
		if err := os.RemoveAll(d.Path); err != nil {
			t.Fatalf("handle kept after Close: %v", err)
		}
	}
}
