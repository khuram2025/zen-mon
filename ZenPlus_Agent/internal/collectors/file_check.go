package collectors

import (
	"context"
	"crypto/md5"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/hex"
	"hash"
	"io"
	"strings"
	"time"

	"zenplus-agent/internal/config"
)

// The on-demand file check (NemesIIS Phase 2b, docs/file-check.md): the
// appliance asks whether exact local paths exist. Never content: only
// whether the path is there, file or directory, size (zero included),
// created and modified times, owner, when it was checked and, for a file,
// SHA-256 and Authenticode status, plus SHA-1/MD5 only when the appliance
// asks for them to match indicators. Paths are opened only through the
// guarded walk (local fixed volume, no reparse point on the path, verified
// final path) and never from the hash cache. Each path ends in one of:
//
//	found            the path was read
//	not_found        the volume answered that the path (or a folder on it) does not exist
//	could_not_check  it could not be established: access denied, a limit (size, budget,
//	                 time, another check running, this host's allow/deny list, the path
//	                 guard) or a read failure (I/O error, changed while read)
//
// "unavailable" (agent older, offline, expired) is the appliance's own
// answer for a server that did not answer; the agent never sends it.
const (
	FileCheckMaxPaths   = 10
	fileCheckMaxFile    = 256 << 20
	fileCheckBudget     = 1 << 30
	FileCheckCapability = "file_check_v1"

	FileFound         = "found"
	FileNotFound      = "not_found"
	FileCouldNotCheck = "could_not_check"
)

type FileCheckResult struct {
	Path      string `json:"path"`
	Pattern   string `json:"pattern,omitempty"` // the wildcard path this file matched (v2)
	State     string `json:"state"`
	Reason    string `json:"reason,omitempty"`
	Kind      string `json:"kind,omitempty"` // file | directory
	Size      *int64 `json:"size,omitempty"` // present (0 included) for a found file
	Created   string `json:"created,omitempty"`
	Modified  string `json:"modified,omitempty"`
	Owner     string `json:"owner,omitempty"`
	CheckedAt string `json:"checked_at"`
	SHA256    string `json:"sha256,omitempty"`
	SHA1      string `json:"sha1,omitempty"`
	MD5       string `json:"md5,omitempty"`
	Signature string `json:"signature,omitempty"`
}

// FileCheckHashes: the extra digests the appliance may ask for (matching
// only). SHA-256 is always computed for a file.
type FileCheckHashes struct{ SHA1, MD5 bool }

// CheckFiles answers one file check. Paths beyond FileCheckMaxPaths are
// answered could_not_check, never silently dropped.
func CheckFiles(ctx context.Context, paths []string, extra FileCheckHashes, local config.FileCheckConfig) []FileCheckResult {
	out := make([]FileCheckResult, 0, len(paths))
	budget := int64(fileCheckBudget)
	for i, p := range paths {
		if _, _, wild := splitPattern(p); wild && i < FileCheckMaxPaths && ctx.Err() == nil {
			out = append(out, checkPattern(ctx, p, extra, local, &budget)...)
			continue
		}
		r := FileCheckResult{Path: truncateUTF8(p, execMaxPathBytes)}
		switch {
		case i >= FileCheckMaxPaths:
			r.State, r.Reason = FileCouldNotCheck, "limit: too many paths"
		case ctx.Err() != nil:
			r.State, r.Reason = FileCouldNotCheck, "limit: the check ran out of time"
		case !execImagePathAllowed(p):
			r.State, r.Reason = FileCouldNotCheck, "refused: not an exact local drive-letter path"
		case !fileCheckAllowed(p, local):
			r.State, r.Reason = FileCouldNotCheck, "refused: outside this host's file check allow list"
		default:
			checkOneFile(p, extra, &r, &budget)
		}
		r.CheckedAt = time.Now().UTC().Format(time.RFC3339)
		out = append(out, r)
	}
	return out
}

func checkOneFile(path string, extra FileCheckHashes, r *FileCheckResult, budget *int64) {
	f, isDir, refused := openGuardedPath(path, true)
	switch refused {
	case "":
	case imageNotFound:
		r.State = FileNotFound
		return
	case imageDenied:
		r.State, r.Reason = FileCouldNotCheck, "access denied"
		return
	case imageNotLocal:
		r.State, r.Reason = FileCouldNotCheck, "refused: not on a local fixed volume, or reached through a link"
		return
	default:
		r.State, r.Reason = FileCouldNotCheck, "read failure: could not be opened"
		return
	}
	defer f.Close()
	before, err := identityOf(f)
	info, serr := f.Stat()
	if err != nil || serr != nil {
		r.State, r.Reason = FileCouldNotCheck, "read failure: could not be read"
		return
	}
	created, owner := fileCreatedOwner(f)
	if !created.IsZero() {
		r.Created = created.Format(time.RFC3339)
	}
	r.Modified = info.ModTime().UTC().Format(time.RFC3339)
	r.Owner = truncateUTF8(owner, 256)
	if isDir {
		r.State, r.Kind = FileFound, "directory"
		return
	}
	r.Kind = "file"
	size := before.size
	r.Size = &size
	if size > fileCheckMaxFile || *budget < size {
		// It exists; only the digests are missing.
		r.State, r.Reason = FileFound, "limit: too large to hash in this check"
		return
	}
	s256 := sha256.New()
	writers := []io.Writer{s256}
	var s1, m5 hash.Hash
	if extra.SHA1 {
		s1 = sha1.New()
		writers = append(writers, s1)
	}
	if extra.MD5 {
		m5 = md5.New()
		writers = append(writers, m5)
	}
	n, err := io.Copy(io.MultiWriter(writers...), io.LimitReader(f, fileCheckMaxFile+1))
	*budget -= n
	if err != nil || n != size {
		r.State, r.Reason, r.Size = FileCouldNotCheck, "read failure: could not be read", nil
		return
	}
	sig := execSignature(f)
	if after, err := identityOf(f); err != nil || after != before {
		r.State, r.Reason, r.Size = FileCouldNotCheck, "read failure: changed while it was read", nil
		return
	}
	r.State, r.SHA256, r.Signature = FileFound, hex.EncodeToString(s256.Sum(nil)), sig
	if s1 != nil {
		r.SHA1 = hex.EncodeToString(s1.Sum(nil))
	}
	if m5 != nil {
		r.MD5 = hex.EncodeToString(m5.Sum(nil))
	}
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
