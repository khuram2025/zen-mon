package collectors

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"strings"
	"time"

	"zenplus-agent/internal/config"
)

// The on-demand file check (NemesIIS Phase 2b, docs/file-check.md): the
// appliance asks whether exact local paths exist. Never file content: only
// whether the file is there, its size, times, SHA-256 and Authenticode
// status. Files are opened only through openExecImage (local fixed volume,
// no reparse point on the path, verified final path) and never from the
// hash cache. Each path ends in one of four states:
//
//	found       the file was read
//	not_found   the volume answered that the file (or a folder on its path) does not exist
//	unavailable it could not be established (access denied, I/O error, changed while read, budget)
//	refused     the path guard or this host's file_check allow/deny list refused it
const (
	FileCheckMaxPaths   = 10
	fileCheckMaxFile    = 256 << 20
	fileCheckBudget     = 1 << 30
	FileCheckCapability = "file_check_v1"
)

type FileCheckResult struct {
	Path      string `json:"path"`
	State     string `json:"state"`
	Reason    string `json:"reason,omitempty"`
	Size      int64  `json:"size,omitempty"`
	Modified  string `json:"modified,omitempty"`
	SHA256    string `json:"sha256,omitempty"`
	Signature string `json:"signature,omitempty"`
}

// CheckFiles answers one file check. paths beyond FileCheckMaxPaths are
// refused, never silently dropped.
func CheckFiles(ctx context.Context, paths []string, local config.FileCheckConfig) []FileCheckResult {
	out := make([]FileCheckResult, 0, len(paths))
	budget := int64(fileCheckBudget)
	for i, p := range paths {
		r := FileCheckResult{Path: truncateUTF8(p, execMaxPathBytes)}
		switch {
		case i >= FileCheckMaxPaths:
			r.State, r.Reason = "refused", "too many paths"
		case ctx.Err() != nil:
			r.State, r.Reason = "unavailable", "the check ran out of time"
		case !execImagePathAllowed(p):
			r.State, r.Reason = "refused", "not a local drive-letter path"
		case !fileCheckAllowed(p, local):
			r.State, r.Reason = "refused", "outside this host's file check allow list"
		default:
			checkOneFile(p, &r, &budget)
		}
		out = append(out, r)
	}
	return out
}

func checkOneFile(path string, r *FileCheckResult, budget *int64) {
	f, refused := openExecImage(path)
	switch refused {
	case "":
	case imageNotFound:
		r.State = "not_found"
		return
	case imageNotLocal:
		r.State, r.Reason = "refused", "not on a local fixed volume, or reached through a link"
		return
	case "not_a_file":
		r.State, r.Reason = "unavailable", "not a file"
		return
	default:
		r.State, r.Reason = "unavailable", "could not be opened"
		return
	}
	defer f.Close()
	before, err := identityOf(f)
	info, serr := f.Stat()
	if err != nil || serr != nil {
		r.State, r.Reason = "unavailable", "could not be read"
		return
	}
	r.Size = before.size
	r.Modified = info.ModTime().UTC().Format(time.RFC3339)
	if before.size > fileCheckMaxFile || *budget < before.size {
		// It exists; only the hash is missing.
		r.State, r.Reason = "found", "too large to hash in this check"
		return
	}
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, fileCheckMaxFile+1))
	*budget -= n
	if err != nil || n != before.size {
		r.State, r.Reason = "unavailable", "could not be read"
		return
	}
	sig := execSignature(f)
	if after, err := identityOf(f); err != nil || after != before {
		r.State, r.Reason = "unavailable", "changed while it was read"
		return
	}
	r.State, r.SHA256, r.Signature = "found", hex.EncodeToString(h.Sum(nil)), sig
}

// fileCheckAllowed applies this host's own allow/deny prefixes (deny wins; an
// empty allow list allows every path the guard accepts).
func fileCheckAllowed(path string, local config.FileCheckConfig) bool {
	under := func(prefix string) bool {
		prefix = strings.TrimRight(strings.TrimSpace(prefix), `\`)
		if prefix == "" {
			return false
		}
		lp, lx := strings.ToLower(path), strings.ToLower(prefix)
		return lp == lx || strings.HasPrefix(lp, lx+`\`)
	}
	for _, d := range local.Deny {
		if under(d) {
			return false
		}
	}
	if len(local.Allow) == 0 {
		return true
	}
	for _, a := range local.Allow {
		if under(a) {
			return true
		}
	}
	return false
}
