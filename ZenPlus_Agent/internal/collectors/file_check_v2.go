package collectors

import (
	"context"
	"path/filepath"
	"strings"
	"time"

	"zenplus-agent/internal/config"
)

// File check v2 (agent 1.18.0, capability file_check_v2; docs/file-check.md):
//
//   - a wildcard (* or ?) in the last part of a path, e.g.
//     C:\inetpub\wwwroot\*.aspx: the folder is opened through the guarded walk
//     and listed through that handle (never re-resolved by name); entries that
//     are reparse points are skipped; each match is checked like an exact path
//     and carries the pattern; at most FileCheckMaxMatches per pattern;
//   - read-only registry checks: does a named key (HKLM or HKU) exist, its
//     last write time, sub-key and value counts and, for a named value, its
//     type and size. Never value data.
const (
	FileCheckV2Capability = "file_check_v2"
	FileCheckMaxMatches   = 100
	maxPatternBytes       = 255
)

type RegistryCheck struct {
	Key   string `json:"key"`
	Value string `json:"value,omitempty"`
}

type RegistryResult struct {
	Key       string `json:"key"`
	Value     string `json:"value,omitempty"`
	State     string `json:"state"`
	Reason    string `json:"reason,omitempty"`
	LastWrite string `json:"last_write,omitempty"`
	SubKeys   *int   `json:"subkeys,omitempty"`
	Values    *int   `json:"values,omitempty"`
	ValueType string `json:"value_type,omitempty"`
	ValueSize *int   `json:"value_size,omitempty"`
	CheckedAt string `json:"checked_at"`
}

// splitPattern returns (folder, pattern) when the last part of path is a
// wildcard pattern; ok is false for an exact path.
func splitPattern(path string) (dir, pattern string, ok bool) {
	i := strings.LastIndex(path, `\`)
	if i < 0 {
		return "", "", false
	}
	last := path[i+1:]
	if !strings.ContainsAny(last, "*?") {
		return "", "", false
	}
	return path[:i], last, true
}

// patternAllowed: * and ? only, no separators, classes, streams or controls.
func patternAllowed(p string) bool {
	if p == "" || len(p) > maxPatternBytes || p == "." || p == ".." {
		return false
	}
	for _, r := range p {
		if r < 0x20 || strings.ContainsRune(`\/:"<>|[]`, r) {
			return false
		}
	}
	return true
}

func matchPattern(pattern, name string) bool {
	ok, err := filepath.Match(strings.ToLower(pattern), strings.ToLower(name))
	return err == nil && ok
}

// checkPattern lists one folder for a pattern; every match is checked like
// an exact path. No match in an existing folder, or a missing folder, is
// not_found for the pattern.
func checkPattern(ctx context.Context, path string, extra FileCheckHashes, local config.FileCheckConfig, budget *int64) []FileCheckResult {
	dir, pattern, _ := splitPattern(path)
	one := func(state, reason string) []FileCheckResult {
		return []FileCheckResult{{Path: truncateUTF8(path, execMaxPathBytes), Pattern: truncateUTF8(path, execMaxPathBytes),
			State: state, Reason: reason, CheckedAt: time.Now().UTC().Format(time.RFC3339)}}
	}
	switch {
	case !patternAllowed(pattern):
		return one(FileCouldNotCheck, "refused: a pattern may use * and ? in the file name only")
	case !execImagePathAllowed(dir):
		return one(FileCouldNotCheck, "refused: the folder must be an exact local drive-letter path")
	case !fileCheckAllowed(dir, local):
		return one(FileCouldNotCheck, "refused: outside this host's file check allow list")
	}
	return listMatches(ctx, dir, pattern, path, extra, local, budget, execImagePathAllowed)
}

// listMatches: the guarded listing of dir and the check of every match
// (exact is the path guard each match must pass; tests pass a local one).
func listMatches(ctx context.Context, dir, pattern, path string, extra FileCheckHashes, local config.FileCheckConfig,
	budget *int64, exact func(string) bool) []FileCheckResult {
	one := func(state, reason string) []FileCheckResult {
		return []FileCheckResult{{Path: truncateUTF8(path, execMaxPathBytes), Pattern: truncateUTF8(path, execMaxPathBytes),
			State: state, Reason: reason, CheckedAt: time.Now().UTC().Format(time.RFC3339)}}
	}
	f, isDir, refused := openGuardedPath(dir, true)
	switch {
	case refused == imageNotFound:
		return one(FileNotFound, "")
	case refused == imageDenied:
		return one(FileCouldNotCheck, "access denied")
	case refused == imageNotLocal:
		return one(FileCouldNotCheck, "refused: not on a local fixed volume, or reached through a link")
	case refused != "":
		return one(FileCouldNotCheck, "read failure: the folder could not be opened")
	case !isDir:
		f.Close()
		return one(FileNotFound, "the folder is a file")
	}
	entries, err := listDirectory(f)
	f.Close()
	if err != nil {
		return one(FileCouldNotCheck, "read failure: the folder could not be listed")
	}
	var out []FileCheckResult
	for _, e := range entries {
		if e.reparse || !matchPattern(pattern, e.name) {
			continue
		}
		if len(out) >= FileCheckMaxMatches {
			out = append(out, one(FileCouldNotCheck, "limit: more than 100 matches; the first 100 are listed")...)
			break
		}
		full := dir + pathSeparator + e.name
		r := FileCheckResult{Path: truncateUTF8(full, execMaxPathBytes), Pattern: truncateUTF8(path, execMaxPathBytes)}
		switch {
		case ctx.Err() != nil:
			r.State, r.Reason = FileCouldNotCheck, "limit: the check ran out of time"
		case !exact(full):
			r.State, r.Reason = FileCouldNotCheck, "refused: the name cannot be checked exactly"
		case !fileCheckAllowed(full, local):
			r.State, r.Reason = FileCouldNotCheck, "refused: outside this host's file check allow list"
		default:
			checkOneFile(full, extra, &r, budget)
		}
		r.CheckedAt = time.Now().UTC().Format(time.RFC3339)
		out = append(out, r)
	}
	if len(out) == 0 {
		return one(FileNotFound, "no name in the folder matches")
	}
	return out
}

// pathSeparator joins a listed name to its folder (Windows: a backslash).
var pathSeparator = string(filepath.Separator)

type dirEntry struct {
	name    string
	reparse bool
}

var registryRoots = map[string]string{
	"HKLM": "HKLM", "HKEY_LOCAL_MACHINE": "HKLM",
	"HKU": "HKU", "HKEY_USERS": "HKU",
}

// splitRegistryKey: ("HKLM"|"HKU", sub-path) for an exact key path.
func splitRegistryKey(key string) (string, string, bool) {
	root, sub, ok := strings.Cut(key, `\`)
	r, known := registryRoots[strings.ToUpper(root)]
	if !ok || !known || sub == "" || len(key) > 512 {
		return "", "", false
	}
	for _, part := range strings.Split(sub, `\`) {
		if part == "" {
			return "", "", false
		}
	}
	for _, c := range key {
		if c < 0x20 || c == '*' || c == '?' {
			return "", "", false
		}
	}
	return r, sub, true
}

func registryAllowed(root, sub string, local config.FileCheckConfig) bool {
	full := root + `\` + sub
	return fileCheckAllowed(full, config.FileCheckConfig{Allow: local.RegistryAllow, Deny: local.RegistryDeny})
}

// CheckRegistry answers registry items (at most FileCheckMaxPaths).
func CheckRegistry(ctx context.Context, items []RegistryCheck, local config.FileCheckConfig) []RegistryResult {
	out := make([]RegistryResult, 0, len(items))
	for i, it := range items {
		r := RegistryResult{Key: truncateUTF8(it.Key, 512), Value: truncateUTF8(it.Value, 256)}
		root, sub, ok := splitRegistryKey(it.Key)
		switch {
		case i >= FileCheckMaxPaths:
			r.State, r.Reason = FileCouldNotCheck, "limit: too many registry keys"
		case ctx.Err() != nil:
			r.State, r.Reason = FileCouldNotCheck, "limit: the check ran out of time"
		case !ok || len(it.Value) > 256 || strings.ContainsFunc(it.Value, func(c rune) bool { return c < 0x20 }):
			r.State, r.Reason = FileCouldNotCheck, "refused: not an exact HKLM or HKU key"
		case !registryAllowed(root, sub, local):
			r.State, r.Reason = FileCouldNotCheck, "refused: outside this host's registry check allow list"
		default:
			checkRegistryKey(root, sub, it.Value, &r)
		}
		r.CheckedAt = time.Now().UTC().Format(time.RFC3339)
		out = append(out, r)
	}
	return out
}
