package collectors

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

// File integrity monitoring (NemesIIS Phase 4, docs/file-integrity.md).
//
// The controller names up to 20 local folders. Windows change notifications
// mark paths as dirty; each cycle compares the dirty paths (or, after a
// notification buffer overflow, an agent start or a policy change, a bounded
// rescan of the folder) with the baseline: size, modification time, file ID
// and the security descriptor first, SHA-256 only for files whose content
// identity changed. Recorded changes: created, modified (old and new hash),
// renamed (paired by file ID), deleted and permissions_changed (owner or
// DACL). Never content.
//
// The baseline lives in the record's own queue (fim-spool.db) and moves only
// in the transaction that queues the batch reporting the change, so a change
// is reported once: a full queue or a crash leaves the baseline where it was
// and the change is found again. Hashing has a per-minute byte budget; a file
// it cannot hash yet stays dirty and is hashed in a later cycle (never
// skipped). A folder's first baseline is recorded silently.
const (
	FileIntegrityCapability = "file_integrity_v1"

	fimMaxRoots             = 20
	fimMaxExclude           = 50
	fimDefaultFiles         = 20000
	fimMaxFiles             = 100000
	fimDefaultHashPerMinute = int64(256 << 20)
	fimMaxHashPerMinute     = int64(2 << 30)
	fimDefaultMaxFile       = int64(64 << 20)
	fimMaxFileBytes         = int64(1 << 30)
	fimMaxDepth             = 32
	fimMaxDirty             = 50000
	// FimMaxEventsPerBatch bounds one batch; the rest stay dirty for the next cycle.
	FimMaxEventsPerBatch = 1000
	// FileIntegrityInterval is how often the dirty paths are compared.
	FileIntegrityInterval = 15 * time.Second

	FimStateBucket = "fim"
	fimEntryPrefix = "f:"
	fimRootPrefix  = "r:"

	fimHashTooLarge  = "too_large"
	fimHashUnread    = "unreadable"
	fimHashNotYet    = "not_hashed"
	fimHashChanged   = "changed"
	fimHashNotFound  = "not_found"
	fimStateOK       = "ok"
	fimStateBaseline = "baselining"
)

// FimEntry is what the baseline keeps for one path.
type FimEntry struct {
	Path   string `json:"p"`
	Dir    bool   `json:"d,omitempty"`
	Size   int64  `json:"s,omitempty"`
	MTime  int64  `json:"m,omitempty"`
	ID     string `json:"i,omitempty"`
	SHA256 string `json:"h,omitempty"`
	Hash   string `json:"hs,omitempty"` // why SHA256 is empty for a file
	SD     string `json:"sd,omitempty"` // digest of owner + DACL
	Owner  string `json:"o,omitempty"`  // owner SID
}

func (e FimEntry) sameContentIdentity(o FimEntry) bool {
	return e.Size == o.Size && e.MTime == o.MTime && e.ID == o.ID
}

// fimSource reads the file system. The Windows source opens every path
// through the guarded handle (local fixed volume, no reparse point) and lists
// folders through their handle; tests use a plain one.
type fimSource interface {
	List(dir string) ([]dirEntry, string)
	Stat(path string) (FimEntry, string)
	// Hash returns the SHA-256 of the file when it still has want's identity;
	// state "" ok, else fimHash* or a refusal.
	Hash(path string, want FimEntry, maxBytes int64) (sum string, read int64, state string)
	Signature(path string) (status, publisher string)
}

// fimWatcher reports what changed under the watched folders since the last
// Drain: notices (path and action), and folders to rescan (a buffer overflow
// or a lost watch).
type fimWatcher interface {
	Watch(roots []config.FileIntegrityPath)
	Drain() (notices []fimNotice, rescan []string)
	Close()
}

// fimNotice is one change notification. The action matters only for a path
// that is gone by the time it is compared: one the folder saw added (and not
// renamed away) existed briefly and is reported as a transient create and
// delete (fimBrief).
type fimNotice struct {
	path   string
	action int
}

const (
	fimNoticeChanged = iota
	fimNoticeAdded
	fimNoticeRenamedAway
)

// fimBrief: what the notifications said about a path not yet compared.
type fimBrief struct {
	path        string
	added       bool
	renamedAway bool
}

type fimRoot struct {
	Path      string `json:"path"`
	Recursive bool   `json:"recursive"`
	State     string `json:"state"`
	Files     int    `json:"files"`
	Error     string `json:"error,omitempty"`
	// Source "iis": a folder read from IIS's configuration (iis_sites).
	Source string `json:"source,omitempty"`
}

// FimEngine is the agent's file integrity state between cycles.
type FimEngine struct {
	mu       sync.Mutex
	src      fimSource
	watcher  fimWatcher
	allowed  func(string) bool // the path guard roots and files must pass
	baseline map[string]FimEntry
	marks    map[string]string // root key -> config key of its last baseline
	loaded   bool
	cfgKey   string
	roots    []fimRoot
	dirty    map[string]string // key -> path
	brief    map[string]*fimBrief
	rescan   map[string]bool // key of a folder to rescan
	budget   int64
	budgetAt time.Time
	overflow int
	// iisStatus: the IIS configuration read for iis_sites (nil when off).
	iisStatus map[string]any
	// MaxEvents bounds one cycle's events (the pipeline lowers it to fit the
	// payload limit); 0 = FimMaxEventsPerBatch.
	MaxEvents int
	// IISConfigDir overrides where IIS's configuration is (tests).
	IISConfigDir func() string
	iis          *fimIIS
	iisRootKeys  map[string]bool
}

// NewFimEngine: src and watcher may be nil (the platform's own are used).
func NewFimEngine(src fimSource, watcher fimWatcher, allowed func(string) bool) *FimEngine {
	if src == nil {
		src = platformFimSource()
	}
	if watcher == nil {
		watcher = platformFimWatcher()
	}
	if allowed == nil {
		allowed = execImagePathAllowed
	}
	return &FimEngine{src: src, watcher: watcher, allowed: allowed, baseline: map[string]FimEntry{},
		marks: map[string]string{}, dirty: map[string]string{}, brief: map[string]*fimBrief{}, rescan: map[string]bool{}}
}

func fimKey(path string) string { return strings.ToLower(path) }

// Load restores the baseline saved with the last queued batch.
func (e *FimEngine) Load(entries map[string][]byte) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.baseline, e.marks = map[string]FimEntry{}, map[string]string{}
	for k, v := range entries {
		switch {
		case strings.HasPrefix(k, fimEntryPrefix):
			var ent FimEntry
			if json.Unmarshal(v, &ent) == nil && ent.Path != "" {
				e.baseline[strings.TrimPrefix(k, fimEntryPrefix)] = ent
			}
		case strings.HasPrefix(k, fimRootPrefix):
			e.marks[strings.TrimPrefix(k, fimRootPrefix)] = string(v)
		}
	}
	e.loaded = true
	e.cfgKey = "" // every folder is rescanned once after a start
}

// Close stops the watcher.
func (e *FimEngine) Close() {
	if e.watcher != nil {
		e.watcher.Close()
	}
}

// FimCycle is one cycle's outcome: the events, the baseline change to commit
// with them, and the status block. Commit applies the change in memory once
// the batch is queued; without Commit nothing moved.
type FimCycle struct {
	Events []model.Metric
	Change map[string][]byte // key -> value; nil value deletes
	Status map[string]any
	commit func()
	// transient: the briefly existing paths this cycle reported; a cycle
	// that is discarded gives their notices back for the next one.
	transient []*fimBrief
}

// Commit applies the cycle's baseline change after its batch was queued.
func (c *FimCycle) Commit() {
	if c.commit != nil {
		c.commit()
		c.commit = nil
	}
}

func normalizeFim(cfg config.FileIntegrityConfig) config.FileIntegrityConfig {
	cfg.MaxFiles = bounded(cfg.MaxFiles, fimDefaultFiles, fimMaxFiles)
	if cfg.HashBytesPerMinute <= 0 {
		cfg.HashBytesPerMinute = fimDefaultHashPerMinute
	}
	cfg.HashBytesPerMinute = min(cfg.HashBytesPerMinute, fimMaxHashPerMinute)
	if cfg.MaxFileBytes <= 0 {
		cfg.MaxFileBytes = fimDefaultMaxFile
	}
	cfg.MaxFileBytes = min(cfg.MaxFileBytes, fimMaxFileBytes)
	if len(cfg.Exclude) > fimMaxExclude {
		cfg.Exclude = cfg.Exclude[:fimMaxExclude]
	}
	return cfg
}

// rootKey is the part of the policy that decides a folder's baseline: a
// change (recursion, exclusions) re-records it silently.
func rootKey(r config.FileIntegrityPath, cfg config.FileIntegrityConfig) string {
	return fmt.Sprint(r.Recursive, "|", strings.ToLower(strings.Join(cfg.Exclude, "\x00")), "|", cfg.MaxFiles)
}

func under(path, dir string) bool {
	p, d := fimKey(path), fimKey(strings.TrimRight(dir, pathSeparator))
	return p == d || strings.HasPrefix(p, d+pathSeparator)
}

// excluded: a pattern without a separator matches any path part (a folder
// excludes its subtree), one with a separator matches the path relative to
// the watched folder. * and ? only, ignoring case.
func excluded(rel string, patterns []string) bool {
	parts := strings.Split(rel, pathSeparator)
	for _, p := range patterns {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		if strings.Contains(p, pathSeparator) {
			if matchPattern(strings.Trim(p, pathSeparator), rel) {
				return true
			}
			continue
		}
		for _, part := range parts {
			if matchPattern(p, part) {
				return true
			}
		}
	}
	return false
}

// Cycle runs one comparison. local is this host's own file check allow/deny
// list, which every watched path must also pass.
func (e *FimEngine) Cycle(cfg config.FileIntegrityConfig, local config.FileCheckConfig, now time.Time) *FimCycle {
	e.mu.Lock()
	defer e.mu.Unlock()
	cfg = normalizeFim(cfg)
	c := &fimRun{e: e, cfg: cfg, local: local, now: now, change: map[string][]byte{},
		next: map[string]*FimEntry{}, seen: map[string]bool{}, gone: map[string]bool{}, briefs: map[string]*fimBrief{}}
	c.prepareRoots()
	c.drainWatcher()
	c.refillBudget()
	c.countRoots()
	c.scan()
	c.pair()
	c.emit()
	c.emitTransient()
	c.fillHashes()
	return c.finish()
}

type fimRun struct {
	e      *FimEngine
	cfg    config.FileIntegrityConfig
	local  config.FileCheckConfig
	now    time.Time
	roots  []config.FileIntegrityPath
	silent map[string]bool // root keys being baselined without events

	// next: the new state of each changed path (nil = gone); seen: visited this cycle.
	next    map[string]*FimEntry
	seen    map[string]bool
	events  []model.Metric
	change  map[string][]byte
	moved   map[string]string // old key -> new key for silent subtree moves
	pending int
	limited map[string]bool
	counts  map[string]int // root key -> paths recorded under it
	cut     bool
	// gone: dirty paths compared this cycle that exist neither now nor in
	// the baseline; briefs: their notices; transient: those reported as a
	// transient create and delete (put back by Discard).
	gone      map[string]bool
	briefs    map[string]*fimBrief
	transient []*fimBrief
}

func (c *fimRun) prepareRoots() {
	e := c.e
	c.silent, c.limited = map[string]bool{}, map[string]bool{}
	var roots []config.FileIntegrityPath
	status := []fimRoot{}
	seen := map[string]bool{}
	paths := append([]config.FileIntegrityPath(nil), c.cfg.Paths...)
	fromIIS := map[string]bool{}
	e.iisStatus = nil
	if c.cfg.IISSites {
		iis := e.readIIS(c.now)
		e.iisStatus = map[string]any{"state": iis.state, "sites": iis.sites}
		if iis.err != "" {
			e.iisStatus["error"] = iis.err
		}
		for _, r := range iis.roots {
			inside := false
			for _, p := range c.cfg.Paths {
				if p.Recursive && under(r.Path, p.Path) || fimKey(strings.TrimRight(p.Path, pathSeparator)) == fimKey(r.Path) {
					inside = true // already watched through the policy's own folder
				}
			}
			if !inside {
				fromIIS[fimKey(r.Path)] = true
				paths = append(paths, r)
			}
		}
	}
	e.iisRootKeys = fromIIS
	overLimit := 0
	for _, r := range paths {
		r.Path = strings.TrimRight(strings.TrimSpace(r.Path), pathSeparator)
		st := fimRoot{Path: truncateUTF8(r.Path, execMaxPathBytes), Recursive: r.Recursive}
		if fromIIS[fimKey(r.Path)] {
			st.Source = "iis"
		}
		switch {
		case len(roots) >= fimMaxRoots && st.Source == "iis":
			overLimit++ // counted in the IIS status, not listed
			continue
		case len(roots) >= fimMaxRoots:
			st.State, st.Error = "refused", "limit: more than 20 folders"
		case !e.allowed(r.Path):
			st.State, st.Error = "refused", "not an exact local drive-letter folder"
		case !fileCheckAllowed(r.Path, c.local):
			st.State, st.Error = "refused", "outside this host's file check allow list"
		case seen[fimKey(r.Path)]:
			continue
		default:
			seen[fimKey(r.Path)] = true
			roots = append(roots, r)
		}
		if st.State != "" {
			status = append(status, st)
		}
	}
	c.roots = roots
	if e.iisStatus != nil {
		skipped := e.iis.skipped
		skipped.Limit += overLimit
		e.iisStatus["skipped"] = skipped
		e.iisStatus["skipped_total"] = skipped.total()
	}
	key := fmt.Sprint(roots, c.cfg.Exclude, c.cfg.MaxFiles)
	if key != e.cfgKey {
		// A start or a policy change: watch the new set and rescan every
		// folder; a folder whose baseline was made under other settings (or
		// never) is re-recorded silently.
		e.cfgKey = key
		e.watcher.Watch(roots)
		for _, r := range roots {
			e.rescan[fimKey(r.Path)] = true
			if e.marks[fimKey(r.Path)] != rootKey(r, c.cfg) {
				c.silent[fimKey(r.Path)] = true
			}
		}
		// Folders no longer watched leave the baseline silently.
		for k, ent := range e.baseline {
			if c.rootOf(ent.Path) == nil {
				c.change[fimEntryPrefix+k] = nil
			}
		}
		for k := range e.marks {
			if !seen[k] {
				c.change[fimRootPrefix+k] = nil
			}
		}
	}
	e.roots = status
}

func (c *fimRun) rootOf(path string) *config.FileIntegrityPath {
	for i := range c.roots {
		r := &c.roots[i]
		if !under(path, r.Path) {
			continue
		}
		rel := strings.TrimPrefix(path[len(r.Path):], pathSeparator)
		if !r.Recursive && strings.Contains(rel, pathSeparator) {
			continue
		}
		return r
	}
	return nil
}

func (c *fimRun) watched(path string) bool {
	r := c.rootOf(path)
	if r == nil || !fileCheckAllowed(path, c.local) {
		return false
	}
	rel := strings.TrimPrefix(path[len(r.Path):], pathSeparator)
	return rel == "" || !excluded(rel, c.cfg.Exclude)
}

func (c *fimRun) drainWatcher() {
	e := c.e
	notices, rescan := e.watcher.Drain()
	for _, n := range notices {
		p := n.path
		if len(e.dirty) >= fimMaxDirty {
			// Too much at once: the folder is rescanned instead.
			if r := c.rootOf(p); r != nil {
				e.rescan[fimKey(r.Path)] = true
				e.overflow++
			}
			continue
		}
		k := fimKey(p)
		e.dirty[k] = p
		b := e.brief[k]
		if b == nil && n.action != fimNoticeAdded {
			continue
		}
		if b == nil {
			b = &fimBrief{}
			e.brief[k] = b
		}
		b.path = p
		switch n.action {
		case fimNoticeAdded:
			b.added, b.renamedAway = true, false
		case fimNoticeRenamedAway:
			b.renamedAway = true // its content lives on under the new name
		}
	}
	for _, d := range rescan {
		e.rescan[fimKey(d)] = true
		e.overflow++
	}
}

func (c *fimRun) refillBudget() {
	e := c.e
	rate := c.cfg.HashBytesPerMinute
	if e.budgetAt.IsZero() {
		e.budget = rate
	} else if el := c.now.Sub(e.budgetAt); el > 0 {
		e.budget = min(rate, e.budget+int64(float64(rate)*el.Minutes()))
	}
	e.budgetAt = c.now
}

// scan visits rescanned folders (a walk: what is there now, and what of the
// baseline under it is gone) and dirty paths.
func (c *fimRun) scan() {
	e := c.e
	for _, r := range c.roots {
		k := fimKey(r.Path)
		if e.rescan[k] {
			c.walkRoot(r)
		}
	}
	for k := range e.rescan {
		if c.rootOf(e.baselinePath(k)) != nil && !c.isRoot(k) {
			c.walk(e.baselinePath(k))
		}
		delete(e.rescan, k)
	}
	keys := make([]string, 0, len(e.dirty))
	for k := range e.dirty {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		p := e.dirty[k]
		delete(e.dirty, k)
		b := e.brief[k]
		delete(e.brief, k)
		if c.seen[k] || !c.watched(p) {
			continue
		}
		c.visit(p)
		if c.gone[k] && b != nil && b.added && !b.renamedAway {
			c.briefs[k] = b
		}
	}
}

// emitTransient reports paths that were added and are gone again before
// they could be compared: a create (hash unavailable: gone before it was
// hashed) and a delete, both marked transient. Within the batch limit; the
// rest wait for the next cycle with their notices.
func (c *fimRun) emitTransient() {
	keys := make([]string, 0, len(c.briefs))
	for k := range c.briefs {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		b := c.briefs[k]
		if c.silentFor(b.path) {
			continue // the folder is recording its first baseline
		}
		if len(c.events)+2 > c.maxEvents() {
			c.cut = true
			c.e.dirty[k], c.e.brief[k] = b.path, b
			c.pending++
			continue
		}
		c.add(map[string]any{"action": "created", "path": b.path, "kind": "unknown", "hash_state": fimHashNotFound,
			"transient": true})
		c.add(map[string]any{"action": "deleted", "path": b.path, "kind": "unknown", "transient": true})
		c.transient = append(c.transient, b)
	}
}

func (e *FimEngine) baselinePath(k string) string {
	if ent, ok := e.baseline[k]; ok {
		return ent.Path
	}
	return k
}

func (c *fimRun) isRoot(k string) bool {
	for _, r := range c.roots {
		if fimKey(r.Path) == k {
			return true
		}
	}
	return false
}

func (c *fimRun) countRoots() {
	c.counts = map[string]int{}
	for _, ent := range c.e.baseline {
		if r := c.rootOf(ent.Path); r != nil {
			c.counts[fimKey(r.Path)]++
		}
	}
}

func (c *fimRun) count(root string) int { return c.counts[fimKey(root)] }

// track keeps the per-folder counts as paths appear and go.
func (c *fimRun) track(k string, cur *FimEntry) {
	_, had := c.e.baseline[k]
	prev, seen := c.next[k]
	path := k
	if cur != nil {
		path = cur.Path
	} else if ent, ok := c.e.baseline[k]; ok {
		path = ent.Path
	}
	r := c.rootOf(path)
	if r == nil {
		return
	}
	before := had
	if seen {
		before = prev != nil
	}
	after := cur != nil
	if before != after {
		if after {
			c.counts[fimKey(r.Path)]++
		} else {
			c.counts[fimKey(r.Path)]--
		}
	}
}

func (c *fimRun) walkRoot(r config.FileIntegrityPath) {
	if _, refused := c.e.src.Stat(r.Path); refused != "" {
		c.e.roots = append(c.e.roots, fimRoot{Path: r.Path, Recursive: r.Recursive, State: "error",
			Error: fimRefusal(refused)})
		if refused == imageNotFound {
			c.goneUnder(r.Path)
		}
		return
	}
	c.walk(r.Path)
}

func fimRefusal(refused string) string {
	switch refused {
	case imageNotFound:
		return "folder not found"
	case imageDenied:
		return "access denied"
	case imageNotLocal:
		return "not on a local fixed volume, or reached through a link"
	}
	return "could not be read"
}

// walk records what is under dir now and marks baseline entries under it
// that are gone.
func (c *fimRun) walk(dir string) {
	present := map[string]bool{}
	var visitDir func(d string, depth int)
	visitDir = func(d string, depth int) {
		if depth > fimMaxDepth {
			return
		}
		list, refused := c.e.src.List(d)
		if refused != "" {
			return
		}
		for _, item := range list {
			if item.reparse {
				continue // never followed, never recorded
			}
			p := d + pathSeparator + item.name
			if !c.watched(p) {
				continue
			}
			r := c.rootOf(p)
			if !c.room(p) {
				continue
			}
			present[fimKey(p)] = true
			if ent := c.visit(p); ent != nil && ent.Dir && r.Recursive {
				visitDir(p, depth+1)
			}
		}
	}
	visitDir(dir, 0)
	for k, ent := range c.e.baseline {
		if under(ent.Path, dir) && fimKey(dir) != k && !present[k] && !c.seen[k] {
			c.seen[k] = true
			c.setNext(k, nil)
		}
	}
}

func (c *fimRun) setNext(k string, cur *FimEntry) {
	c.track(k, cur)
	c.next[k] = cur
}

// room: a path not in the baseline fits under its folder's max_files.
func (c *fimRun) room(p string) bool {
	if _, known := c.e.baseline[fimKey(p)]; known {
		return true
	}
	if prev, ok := c.next[fimKey(p)]; ok && prev != nil {
		return true
	}
	r := c.rootOf(p)
	if r == nil {
		return false
	}
	if c.count(r.Path) >= c.cfg.MaxFiles {
		c.limited[fimKey(r.Path)] = true
		return false
	}
	return true
}

func (c *fimRun) goneUnder(dir string) {
	for k, ent := range c.e.baseline {
		if under(ent.Path, dir) && !c.seen[k] {
			c.seen[k] = true
			c.setNext(k, nil)
		}
	}
}

// visit compares one path with the baseline; a new folder in a recursive
// root is walked. Returns the path's current entry (nil when gone).
func (c *fimRun) visit(p string) *FimEntry {
	k := fimKey(p)
	if c.seen[k] {
		return c.next[k]
	}
	c.seen[k] = true
	cur, refused := c.e.src.Stat(p)
	old, known := c.e.baseline[k]
	switch refused {
	case "":
	case imageNotFound:
		if !known {
			c.gone[k] = true
		}
		if known {
			c.setNext(k, nil)
			if old.Dir {
				c.goneUnder(p)
			}
		}
		return nil
	default:
		return nil // unreadable now: keep the baseline, try again on the next rescan
	}
	if c.isRoot(k) {
		return &cur
	}
	if !known && !c.room(p) {
		return nil
	}
	if !known {
		// A new path's folder is recorded too (folder renames pair by its ID).
		if i := strings.LastIndex(p, pathSeparator); i > 0 {
			parent := p[:i]
			if _, had := c.e.baseline[fimKey(parent)]; !had && !c.isRoot(fimKey(parent)) && c.watched(parent) {
				c.visit(parent)
			}
		}
	}
	if known && !cur.Dir {
		cur.SHA256, cur.Hash = old.SHA256, old.Hash
	}
	if !known || cur.Dir != old.Dir || !cur.sameContentIdentity(old) || cur.SD != old.SD {
		c.setNext(k, &cur)
	}
	if cur.Dir && !known {
		if r := c.rootOf(p); r != nil && r.Recursive {
			c.walk(p)
		}
	}
	return &cur
}

type fimPair struct{ oldKey, newKey string }

// pair turns a gone path and a new path with the same file ID into a rename;
// paths under a renamed folder move silently with it.
func (c *fimRun) pair() {
	// File IDs are reused (a deleted file's ID may go to the next new file),
	// so a rename also keeps size and modification time (files).
	type identity struct {
		id          string
		size, mtime int64
	}
	ident := func(e FimEntry) identity {
		if e.Dir {
			return identity{id: e.ID}
		}
		return identity{e.ID, e.Size, e.MTime}
	}
	byID := map[identity]string{}
	for k, v := range c.next {
		if v != nil && v.ID != "" {
			if _, had := c.e.baseline[k]; !had {
				byID[ident(*v)] = k
			}
		}
	}
	c.moved = map[string]string{}
	var dirs []fimPair
	for k, v := range c.next {
		old, had := c.e.baseline[k]
		if v != nil || !had || old.ID == "" {
			continue
		}
		if nk, ok := byID[ident(old)]; ok {
			c.moved[k] = nk
			if old.Dir {
				dirs = append(dirs, fimPair{k, nk})
			}
		}
	}
	for ok, nk := range c.moved {
		for _, d := range dirs {
			if ok != d.oldKey && under(ok, d.oldKey) && nk == d.newKey+ok[len(d.oldKey):] {
				c.moved[ok] = "\x00" + nk // silent: its folder's rename reports it
			}
		}
	}
}

func (c *fimRun) silentFor(path string) bool {
	r := c.rootOf(path)
	return r != nil && c.silent[fimKey(r.Path)]
}

// emit builds the events in path order, hashing changed files within the
// budget; what does not fit (budget or batch size) stays dirty.
func (c *fimRun) emit() {
	keys := make([]string, 0, len(c.next))
	for k := range c.next {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	movedTo := map[string]string{}
	for o, n := range c.moved {
		movedTo[strings.TrimPrefix(n, "\x00")] = o
	}
	for _, k := range keys {
		cur := c.next[k]
		old, had := c.e.baseline[k]
		if len(c.events) >= c.maxEvents() {
			c.cut = true
			c.keepDirty(k, cur, old)
			if o, ok := movedTo[k]; ok {
				c.e.dirty[o] = c.e.baseline[o].Path // the old half is compared again with it
			}
			continue
		}
		path := old.Path
		if cur != nil {
			path = cur.Path
		}
		silent := c.silentFor(path)
		switch {
		case cur == nil && had:
			if _, ok := c.moved[k]; ok {
				continue // written with the new path, in one step with the old one
			}
			c.change[fimEntryPrefix+k] = nil
			if !silent {
				c.add(map[string]any{"action": "deleted", "path": old.Path, "kind": kind(old.Dir),
					"old_sha256": old.SHA256, "old_size": sizeOf(old)})
			}
		case cur != nil && !had:
			if o, ok := movedTo[k]; ok {
				prev := c.e.baseline[o]
				cur.SHA256, cur.Hash = prev.SHA256, prev.Hash
				if !cur.sameContentIdentity(prev) && !cur.Dir {
					cur.SHA256, cur.Hash = "", fimHashNotYet
				}
				c.change[fimEntryPrefix+o] = nil
				c.put(k, *cur)
				if !silent && !strings.HasPrefix(c.moved[o], "\x00") {
					c.add(map[string]any{"action": "renamed", "path": cur.Path, "old_path": prev.Path,
						"kind": kind(prev.Dir), "sha256": prev.SHA256, "size": sizeOf(prev)})
				}
				continue
			}
			if !cur.Dir && !silent && !c.hash(k, cur) {
				continue
			}
			if cur.Hash == "" && !cur.Dir && silent {
				cur.Hash = fimHashNotYet
			}
			c.put(k, *cur)
			if !silent {
				ev := map[string]any{"action": "created", "path": cur.Path, "kind": kind(cur.Dir), "owner": cur.Owner}
				c.fileFacts(ev, *cur)
				c.add(ev)
			}
		case cur != nil:
			contentChanged := !cur.Dir && !cur.sameContentIdentity(old)
			if contentChanged && !silent && !c.hash(k, cur) {
				continue
			}
			if contentChanged && silent {
				cur.SHA256, cur.Hash = "", fimHashNotYet
			}
			c.put(k, *cur)
			if silent {
				continue
			}
			if contentChanged && (cur.SHA256 != old.SHA256 || cur.SHA256 == "") {
				ev := map[string]any{"action": "modified", "path": cur.Path, "kind": "file",
					"old_sha256": old.SHA256, "old_size": old.Size}
				c.fileFacts(ev, *cur)
				c.add(ev)
			}
			if cur.SD != old.SD && old.SD != "" {
				c.add(map[string]any{"action": "permissions_changed", "path": cur.Path, "kind": kind(cur.Dir),
					"owner": cur.Owner, "old_owner": old.Owner})
			}
		}
	}
}

func (c *fimRun) maxEvents() int {
	if c.e.MaxEvents > 0 && c.e.MaxEvents < FimMaxEventsPerBatch {
		return c.e.MaxEvents
	}
	return FimMaxEventsPerBatch
}

func (c *fimRun) keepDirty(k string, cur *FimEntry, old FimEntry) {
	switch {
	case cur != nil:
		c.e.dirty[k] = cur.Path
	case old.Path != "":
		c.e.dirty[k] = old.Path
	}
	c.pending++
}

// hash fills cur's digest when the budget allows. false: not now (the path
// stays dirty for a later cycle).
func (c *fimRun) hash(k string, cur *FimEntry) bool {
	cur.SHA256, cur.Hash = "", ""
	if cur.Size > c.cfg.MaxFileBytes {
		cur.Hash = fimHashTooLarge
		return true
	}
	if !c.mayHash(cur.Size) {
		c.keepDirty(k, cur, FimEntry{})
		return false
	}
	sum, n, state := c.e.src.Hash(cur.Path, *cur, c.cfg.MaxFileBytes)
	c.e.budget -= n
	switch state {
	case "":
		cur.SHA256 = sum
	case fimHashChanged:
		c.keepDirty(k, cur, FimEntry{}) // changing right now: look again next cycle
		return false
	case fimHashNotFound:
		return false // gone again: the next notification or rescan reports it
	default:
		cur.Hash = fimHashUnread
	}
	return true
}

// mayHash: within the budget, or the budget is full (a file larger than a
// minute's budget is hashed then, and the debt delays what follows).
func (c *fimRun) mayHash(size int64) bool {
	return size <= c.e.budget || c.e.budget >= c.cfg.HashBytesPerMinute
}

func (c *fimRun) fileFacts(ev map[string]any, cur FimEntry) {
	if cur.Dir {
		return
	}
	ev["size"] = cur.Size
	if cur.SHA256 != "" {
		ev["sha256"] = cur.SHA256
	} else if cur.Hash != "" {
		ev["hash_state"] = cur.Hash
	}
	if cur.MTime != 0 {
		ev["modified"] = time.Unix(0, cur.MTime).UTC().Format(time.RFC3339)
	}
	if isPortableExecutable(cur.Path) {
		status, publisher := c.e.src.Signature(cur.Path)
		ev["signature"] = status
		if publisher != "" {
			ev["publisher"] = truncateUTF8(publisher, 256)
		}
	}
}

func isPortableExecutable(path string) bool {
	i := strings.LastIndex(path, ".")
	if i < 0 {
		return false
	}
	switch strings.ToLower(path[i+1:]) {
	case "exe", "dll", "sys", "ocx", "scr", "cpl", "drv", "efi", "mui":
		return true
	}
	return false
}

func kind(dir bool) string {
	if dir {
		return "directory"
	}
	return "file"
}

func sizeOf(e FimEntry) any {
	if e.Dir {
		return nil
	}
	return e.Size
}

func (c *fimRun) put(k string, ent FimEntry) {
	b, _ := json.Marshal(ent)
	c.change[fimEntryPrefix+k] = b
}

func (c *fimRun) add(data map[string]any) {
	for key, v := range data {
		if s, ok := v.(string); ok {
			if s == "" {
				delete(data, key)
				continue
			}
			data[key] = truncateUTF8(s, execMaxPathBytes)
		}
		if v == nil {
			delete(data, key)
		}
	}
	data["root"] = ""
	if r := c.rootOf(data["path"].(string)); r != nil {
		data["root"] = r.Path
	}
	data["detected_at"] = c.now.UTC().Format(time.RFC3339Nano)
	sum := sha256.Sum256([]byte(fmt.Sprint(data["action"], "|", data["path"], "|", data["old_path"], "|",
		data["sha256"], "|", data["old_sha256"], "|", data["owner"], "|", c.now.UnixNano())))
	data["event_uid"] = hex.EncodeToString(sum[:])
	c.events = append(c.events, model.Metric{Kind: "file_event", Timestamp: c.now.UTC(), Data: data})
}

// fillHashes hashes baseline files recorded without a digest (a first
// baseline), silently, with what is left of the budget.
func (c *fimRun) fillHashes() {
	keys := make([]string, 0)
	for k, ent := range c.e.baseline {
		if !ent.Dir && ent.Hash == fimHashNotYet && c.change[fimEntryPrefix+k] == nil {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	for _, k := range keys {
		if _, edited := c.change[fimEntryPrefix+k]; edited {
			continue
		}
		ent := c.e.baseline[k]
		if ent.Size > c.cfg.MaxFileBytes {
			ent.Hash = fimHashTooLarge
			c.put(k, ent)
			continue
		}
		if !c.mayHash(ent.Size) {
			c.pending++
			continue
		}
		sum, n, state := c.e.src.Hash(ent.Path, ent, c.cfg.MaxFileBytes)
		c.e.budget -= n
		switch state {
		case "":
			ent.SHA256, ent.Hash = sum, ""
			c.put(k, ent)
		case fimHashChanged, fimHashNotFound:
			c.e.dirty[k] = ent.Path // it is changing: the comparison reports it
		default:
			ent.Hash = fimHashUnread
			c.put(k, ent)
		}
	}
}

func (c *fimRun) finish() *FimCycle {
	e := c.e
	for _, r := range c.roots {
		k := fimKey(r.Path)
		if c.silent[k] {
			c.change[fimRootPrefix+k] = []byte(rootKey(r, c.cfg))
		}
	}
	change := c.change
	// Empty IIS discovery still needs an array for the status-only batch.
	roots := append([]fimRoot{}, e.roots...)
	for _, r := range c.roots {
		st := fimRoot{Path: truncateUTF8(r.Path, execMaxPathBytes), Recursive: r.Recursive, State: fimStateOK,
			Files: c.count(r.Path)}
		if e.iisRootKeys[fimKey(r.Path)] {
			st.Source = "iis"
		}
		if c.silent[fimKey(r.Path)] {
			st.State = fimStateBaseline
		}
		if c.limited[fimKey(r.Path)] {
			st.State, st.Error = "limit", fmt.Sprintf("more than %d files: the rest are not watched", c.cfg.MaxFiles)
		}
		failed := false
		for _, x := range e.roots {
			if fimKey(x.Path) == fimKey(r.Path) {
				failed = true
			}
		}
		if !failed {
			roots = append(roots, st)
		}
	}
	notHashed := 0
	for k, ent := range e.baseline {
		if v, edited := change[fimEntryPrefix+k]; edited {
			continue
		} else if _ = v; !ent.Dir && ent.Hash == fimHashNotYet {
			notHashed++
		}
	}
	for k, v := range change {
		var ent FimEntry
		if strings.HasPrefix(k, fimEntryPrefix) && v != nil && json.Unmarshal(v, &ent) == nil && !ent.Dir && ent.Hash == fimHashNotYet {
			notHashed++
		}
	}
	status := map[string]any{
		"roots": roots, "events": len(c.events), "pending": c.pending + len(e.dirty),
		"not_hashed": notHashed, "overflows": e.overflow, "max_files": c.cfg.MaxFiles,
		"hash_bytes_per_minute": c.cfg.HashBytesPerMinute, "cut": c.cut,
	}
	if e.iisStatus != nil {
		status["iis"] = e.iisStatus
	}
	return &FimCycle{Events: c.events, Change: change, Status: status, transient: c.transient, commit: func() {
		e.mu.Lock()
		defer e.mu.Unlock()
		for k, v := range change {
			switch {
			case strings.HasPrefix(k, fimEntryPrefix):
				key := strings.TrimPrefix(k, fimEntryPrefix)
				if v == nil {
					delete(e.baseline, key)
					continue
				}
				var ent FimEntry
				if json.Unmarshal(v, &ent) == nil {
					e.baseline[key] = ent
				}
			case strings.HasPrefix(k, fimRootPrefix):
				key := strings.TrimPrefix(k, fimRootPrefix)
				if v == nil {
					delete(e.marks, key)
				} else {
					e.marks[key] = string(v)
				}
			}
		}
		e.overflow = 0
	}}
}

// Discard forgets a cycle whose batch could not be queued: every path it
// looked at is compared again next time.
func (e *FimEngine) Discard(c *FimCycle) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for k := range c.Change {
		if strings.HasPrefix(k, fimEntryPrefix) {
			key := strings.TrimPrefix(k, fimEntryPrefix)
			if ent, ok := e.baseline[key]; ok {
				e.dirty[key] = ent.Path
				continue
			}
			var ent FimEntry
			if v := c.Change[k]; v != nil && json.Unmarshal(v, &ent) == nil {
				e.dirty[key] = ent.Path
			}
		}
	}
	for _, b := range c.transient {
		e.dirty[fimKey(b.path)], e.brief[fimKey(b.path)] = b.path, b
	}
	e.cfgKey = "" // a silent baseline not stored is made again
}
