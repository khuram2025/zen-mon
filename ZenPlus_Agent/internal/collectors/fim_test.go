package collectors

import (
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"testing"
	"time"

	"zenplus-agent/internal/config"
)

// fakeWatcher hands the engine the paths a test says changed.
type fakeWatcher struct {
	paths, rescan []string
	notices       []fimNotice // with actions; paths are plain change notices
	watched       []config.FileIntegrityPath
}

func (w *fakeWatcher) Watch(r []config.FileIntegrityPath) { w.watched = r }
func (w *fakeWatcher) Drain() ([]fimNotice, []string) {
	n := w.notices
	for _, p := range w.paths {
		n = append(n, fimNotice{path: p})
	}
	r := w.rescan
	w.paths, w.notices, w.rescan = nil, nil, nil
	return n, r
}
func (w *fakeWatcher) Close() {}

type fimHarness struct {
	anyRoot bool // events may come from folders other than dir (IIS sites)
	t       *testing.T
	dir     string
	w       *fakeWatcher
	e       *FimEngine
	cfg     config.FileIntegrityConfig
	local   config.FileCheckConfig
	now     time.Time
	stored  map[string][]byte // the "spool" state
	refuse  bool              // the queue is full

	lastStatus map[string]any
	lastEvents *FimCycle
}

func newFimHarness(t *testing.T) *fimHarness {
	dir := t.TempDir()
	h := &fimHarness{t: t, dir: dir, w: &fakeWatcher{}, now: time.Now(), stored: map[string][]byte{}}
	h.cfg = config.FileIntegrityConfig{Enabled: true, Paths: []config.FileIntegrityPath{{Path: dir, Recursive: true}}}
	h.restart()
	return h
}

func (h *fimHarness) restart() {
	h.e = NewFimEngine(guardedFimSource{}, h.w, filepath.IsAbs)
	h.e.Load(h.stored)
}

func (h *fimHarness) write(rel, content string) string {
	p := filepath.Join(h.dir, filepath.FromSlash(strings.ReplaceAll(rel, `\`, "/")))
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		h.t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		h.t.Fatal(err)
	}
	h.w.paths = append(h.w.paths, p)
	return p
}

// cycle runs one cycle and "queues" it: returns "action path [old_path]" lines.
func (h *fimHarness) cycle() []string {
	h.now = h.now.Add(time.Minute)
	c := h.e.Cycle(h.cfg, h.local, h.now)
	if h.refuse {
		h.e.Discard(c)
		return nil
	}
	for k, v := range c.Change {
		if v == nil {
			delete(h.stored, k)
		} else {
			h.stored[k] = v
		}
	}
	c.Commit()
	var out []string
	for _, ev := range c.Events {
		if ev.Kind != "file_event" || ev.Data["event_uid"] == "" || (!h.anyRoot && ev.Data["root"] != h.dir) {
			h.t.Fatalf("event shape: %+v", ev)
		}
		line := ev.Data["action"].(string) + " " + strings.TrimPrefix(ev.Data["path"].(string), h.dir)
		if o, ok := ev.Data["old_path"]; ok {
			line += " <- " + strings.TrimPrefix(o.(string), h.dir)
		}
		out = append(out, line)
	}
	sort.Strings(out)
	h.lastStatus = c.Status
	h.lastEvents = c
	return out
}

func equal(t *testing.T, got []string, want ...string) {
	t.Helper()
	sort.Strings(want)
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("events:\n got  %q\n want %q", got, want)
	}
}

func TestFimBaselineIsSilentThenEveryChangeIsReported(t *testing.T) {
	h := newFimHarness(t)
	h.write("a.txt", "one")
	h.write(`site\web.config`, "<config/>")
	equal(t, h.cycle()) // first baseline: nothing reported
	if roots := h.lastStatus["roots"].([]fimRoot); len(roots) != 1 || roots[0].State != fimStateBaseline || roots[0].Files != 3 {
		t.Fatalf("baseline status: %+v", roots)
	}
	equal(t, h.cycle()) // the baseline is hashed silently in the background
	if h.lastStatus["not_hashed"].(int) != 0 {
		t.Fatalf("baseline not hashed: %+v", h.lastStatus)
	}

	sep := string(filepath.Separator)
	h.write("b.exe", "MZ new")
	h.write(`site\web.config`, "<config changed='yes'/>")
	got := h.cycle()
	equal(t, got, "created "+sep+"b.exe", "modified "+sep+"site"+sep+"web.config")
	var mod map[string]any
	for _, ev := range h.lastEvents.Events {
		if ev.Data["action"] == "modified" {
			mod = ev.Data
		}
	}
	if mod["old_sha256"] == "" || mod["sha256"] == "" || mod["old_sha256"] == mod["sha256"] {
		t.Fatalf("modified carries old and new hash: %+v", mod)
	}

	// Rename (same file ID) and delete.
	if err := os.Rename(filepath.Join(h.dir, "a.txt"), filepath.Join(h.dir, "renamed.txt")); err != nil {
		t.Fatal(err)
	}
	h.w.paths = append(h.w.paths, filepath.Join(h.dir, "a.txt"), filepath.Join(h.dir, "renamed.txt"))
	os.Remove(filepath.Join(h.dir, "b.exe"))
	h.w.paths = append(h.w.paths, filepath.Join(h.dir, "b.exe"))
	equal(t, h.cycle(), "renamed "+sep+"renamed.txt <- "+sep+"a.txt", "deleted "+sep+"b.exe")

	// Permissions (os.Chmod changes only the read-only attribute on Windows;
	// the DACL digest is checked there by the Windows validation).
	if runtime.GOOS != "windows" {
		// With a private umask the file already has mode 0600. Remove
		// owner write permission so this always exercises a real change.
		if err := os.Chmod(filepath.Join(h.dir, "renamed.txt"), 0o400); err != nil {
			t.Fatal(err)
		}
		h.w.paths = append(h.w.paths, filepath.Join(h.dir, "renamed.txt"))
		equal(t, h.cycle(), "permissions_changed "+sep+"renamed.txt")
	}

	// A touch without a content change reports nothing.
	p := filepath.Join(h.dir, "renamed.txt")
	later := time.Now().Add(time.Hour)
	os.Chtimes(p, later, later)
	h.w.paths = append(h.w.paths, p)
	equal(t, h.cycle())
}

func TestFimFolderRenameIsOneEventAndRestartRecovers(t *testing.T) {
	h := newFimHarness(t)
	h.write(`old\x.aspx`, "x")
	h.write(`old\y.aspx`, "y")
	h.cycle()
	h.cycle()
	sep := string(filepath.Separator)
	if err := os.Rename(filepath.Join(h.dir, "old"), filepath.Join(h.dir, "new")); err != nil {
		t.Fatal(err)
	}
	h.w.paths = append(h.w.paths, filepath.Join(h.dir, "old"), filepath.Join(h.dir, "new"))
	equal(t, h.cycle(), "renamed "+sep+"new <- "+sep+"old")

	// Changes while the agent was stopped are found by the start rescan.
	h.write(`new\x.aspx`, "tampered")
	os.Remove(filepath.Join(h.dir, "new", "y.aspx"))
	h.write("shell.aspx", "<% eval %>")
	h.w.paths = nil // no notifications reach a stopped agent
	h.restart()
	equal(t, h.cycle(), "modified "+sep+"new"+sep+"x.aspx", "deleted "+sep+"new"+sep+"y.aspx", "created "+sep+"shell.aspx")
}

func TestFimRefusedQueueReportsTheChangeLater(t *testing.T) {
	h := newFimHarness(t)
	h.write("a.txt", "1")
	h.cycle()
	h.cycle()
	h.write("a.txt", "22")
	h.refuse = true
	h.cycle() // the queue is full: nothing moves
	h.refuse = false
	sep := string(filepath.Separator)
	equal(t, h.cycle(), "modified "+sep+"a.txt")
	equal(t, h.cycle())
}

func TestFimBudgetHoldsTheFileUntilItCanBeHashed(t *testing.T) {
	h := newFimHarness(t)
	h.cfg.HashBytesPerMinute = 10
	h.cycle()
	h.write("a_small.txt", "12345")
	h.write("z_big.bin", strings.Repeat("z", 25))
	sep := string(filepath.Separator)
	equal(t, h.cycle(), "created "+sep+"a_small.txt") // 5 of 10 left: the big file is held, not skipped
	if h.lastStatus["pending"].(int) == 0 {
		t.Fatalf("held file not counted as pending: %+v", h.lastStatus)
	}
	// A full budget hashes a file larger than a minute's budget; the debt waits.
	equal(t, h.cycle(), "created "+sep+"z_big.bin")
	h.write("again.txt", "1")
	equal(t, h.cycle()) // -15 + 10: still in debt
	equal(t, h.cycle(), "created "+sep+"again.txt")
}

func TestFimLimitsExclusionsAndRefusedFolders(t *testing.T) {
	h := newFimHarness(t)
	h.cfg.HashBytesPerMinute = 1 << 20
	h.cfg.MaxFileBytes = 4
	h.cfg.Exclude = []string{"*.log", "cache", "site" + string(filepath.Separator) + "tmp*"}
	h.cfg.Paths = append(h.cfg.Paths, config.FileIntegrityPath{Path: "relative"}, config.FileIntegrityPath{Path: h.dir + string(filepath.Separator) + "deny"})
	h.local.Deny = []string{h.dir + string(filepath.Separator) + "deny"}
	h.cycle()
	roots := h.lastStatus["roots"].([]fimRoot)
	var refused []string
	for _, r := range roots {
		if r.State == "refused" {
			refused = append(refused, r.Error)
		}
	}
	if len(refused) != 2 {
		t.Fatalf("refused folders: %+v", roots)
	}
	h.write("app.log", "x")
	h.write(`cache\c.bin`, "x")
	h.write(`site\tmp1.txt`, "x")
	h.write(`site\keep.txt`, "x")
	h.write("large.bin", "123456")
	sep := string(filepath.Separator)
	equal(t, h.cycle(), "created "+sep+"site", "created "+sep+"site"+sep+"keep.txt", "created "+sep+"large.bin")
	for _, ev := range h.lastEvents.Events {
		if strings.HasSuffix(ev.Data["path"].(string), "large.bin") && (ev.Data["hash_state"] != fimHashTooLarge || ev.Data["sha256"] != nil) {
			t.Fatalf("a file over max_file_bytes is reported without a hash: %+v", ev.Data)
		}
	}

	h2 := newFimHarness(t)
	h2.cfg.MaxFiles = 2
	for _, n := range []string{"1", "2", "3", "4"} {
		h2.write(n+".txt", n)
	}
	h2.cycle()
	if r := h2.lastStatus["roots"].([]fimRoot)[0]; r.State != "limit" || r.Files != 2 {
		t.Fatalf("file limit: %+v", r)
	}
}

func TestFimOverflowRescanAndRemovedFolder(t *testing.T) {
	h := newFimHarness(t)
	h.write("a.txt", "a")
	h.cycle()
	h.cycle()
	// A notification buffer overflow: no paths, the folder is rescanned.
	os.WriteFile(filepath.Join(h.dir, "quiet.txt"), []byte("q"), 0o644)
	h.w.rescan = []string{h.dir}
	sep := string(filepath.Separator)
	equal(t, h.cycle(), "created "+sep+"quiet.txt")
	if h.lastStatus["overflows"].(int) != 1 {
		t.Fatalf("overflow counted: %+v", h.lastStatus)
	}
	// A folder taken out of the policy leaves the baseline silently.
	other := t.TempDir()
	h.cfg.Paths = []config.FileIntegrityPath{{Path: other, Recursive: true}}
	h.cycle()
	for k := range h.stored {
		if strings.HasPrefix(k, fimEntryPrefix) && strings.Contains(k, strings.ToLower(h.dir)) {
			t.Fatalf("baseline of a removed folder kept: %s", k)
		}
	}
}

// Codex's TestLabBriefFile: a file created and deleted between two cycles
// leaves nothing to compare, but the folder said it was added. It is
// reported as a transient create (hash unavailable) and delete.
func TestFimBriefFileIsReportedAsTransientCreateAndDelete(t *testing.T) {
	h := newFimHarness(t)
	h.write("keep.txt", "x")
	h.cfg.Exclude = []string{"*.log"}
	h.cycle()
	h.cycle()
	sep := string(filepath.Separator)
	added := func(rel string) fimNotice { return fimNotice{path: filepath.Join(h.dir, rel), action: fimNoticeAdded} }

	h.w.notices = append(h.w.notices, added("brief.aspx"), fimNotice{path: filepath.Join(h.dir, "brief.aspx")})
	equal(t, h.cycle(), "created "+sep+"brief.aspx", "deleted "+sep+"brief.aspx")
	for _, ev := range h.lastEvents.Events {
		if ev.Data["transient"] != true || ev.Data["kind"] != "unknown" || ev.Data["sha256"] != nil {
			t.Fatalf("transient record: %+v", ev.Data)
		}
	}
	if h.lastEvents.Events[0].Data["action"] == "created" && h.lastEvents.Events[0].Data["hash_state"] != fimHashNotFound {
		t.Fatalf("the create says why there is no hash: %+v", h.lastEvents.Events[0].Data)
	}
	equal(t, h.cycle()) // reported once

	// Renamed away (a temporary file saved under its final name): the content
	// lives on, so only the final name is reported. An excluded name is never reported.
	h.w.notices = append(h.w.notices, added("~tmp1.aspx"), fimNotice{path: filepath.Join(h.dir, "~tmp1.aspx"),
		action: fimNoticeRenamedAway}, added("x.log"))
	h.write("final.aspx", "<%@ Page %>")
	equal(t, h.cycle(), "created "+sep+"final.aspx")

	// A path that exists but is over the file limit is not "gone".
	h.cfg.MaxFiles = 2
	h.cycle() // other settings: the folder's baseline is recorded again, silently
	h.w.notices = append(h.w.notices, added("over.txt"))
	h.write("over.txt", "y")
	if got := h.cycle(); len(got) != 0 {
		t.Fatalf("a file kept out by the limit is neither recorded nor transient: %q", got)
	}
	if roots := h.lastStatus["roots"].([]fimRoot); roots[0].State != "limit" {
		t.Fatalf("the folder is at its limit: %+v", roots)
	}
	h.cfg.MaxFiles = 0
	h.cycle()

	// Bounded per batch: what does not fit waits for the next cycle; a refused
	// batch gives its transient paths back.
	h.e.MaxEvents = 2
	h.w.notices = append(h.w.notices, added("t1.txt"), added("t2.txt"))
	equal(t, h.cycle(), "created "+sep+"t1.txt", "deleted "+sep+"t1.txt")
	h.refuse = true
	h.cycle()
	h.refuse = false
	equal(t, h.cycle(), "created "+sep+"t2.txt", "deleted "+sep+"t2.txt")
	equal(t, h.cycle())
}

func TestFimFirstBaselineReportsNoTransientFiles(t *testing.T) {
	h := newFimHarness(t)
	h.w.notices = append(h.w.notices, fimNotice{path: filepath.Join(h.dir, "brief.txt"), action: fimNoticeAdded})
	equal(t, h.cycle())
	equal(t, h.cycle())
}
