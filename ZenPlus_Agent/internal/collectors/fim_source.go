package collectors

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
)

// guardedFimSource reads through the guarded handle: every path is opened
// with openGuardedPath (on Windows a local fixed volume, no reparse point on
// the path, verified final path), folders are listed through their handle,
// and a digest is kept only when the file kept its identity while read.
type guardedFimSource struct{}

func (guardedFimSource) List(dir string) ([]dirEntry, string) {
	f, isDir, refused := openGuardedPath(dir, true)
	if refused != "" {
		return nil, refused
	}
	defer f.Close()
	if !isDir {
		return nil, "not_a_folder"
	}
	list, err := listDirectory(f)
	if err != nil {
		return nil, "unavailable"
	}
	return list, ""
}

func (guardedFimSource) Stat(path string) (FimEntry, string) {
	f, isDir, refused := openGuardedPath(path, true)
	if refused != "" {
		return FimEntry{}, refused
	}
	defer f.Close()
	id, err := identityOf(f)
	if err != nil {
		return FimEntry{}, "unavailable"
	}
	ent := FimEntry{Path: path, Dir: isDir, MTime: id.mtime, ID: fmt.Sprintf("%x:%x", id.volume, id.file)}
	if !isDir {
		ent.Size = id.size
	}
	ent.SD, ent.Owner = fimSecurity(f)
	return ent, ""
}

func (guardedFimSource) Hash(path string, want FimEntry, maxBytes int64) (string, int64, string) {
	f, isDir, refused := openGuardedPath(path, false)
	switch {
	case refused == imageNotFound:
		return "", 0, fimHashNotFound
	case refused != "" || isDir:
		return "", 0, fimHashUnread
	}
	defer f.Close()
	before, err := identityOf(f)
	if err != nil {
		return "", 0, fimHashUnread
	}
	if before.size != want.Size || before.mtime != want.MTime || fmt.Sprintf("%x:%x", before.volume, before.file) != want.ID {
		return "", 0, fimHashChanged
	}
	if before.size > maxBytes {
		return "", 0, fimHashTooLarge
	}
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, maxBytes+1))
	if err != nil {
		return "", n, fimHashUnread
	}
	if after, err := identityOf(f); err != nil || after != before || n != before.size {
		return "", n, fimHashChanged
	}
	return hex.EncodeToString(h.Sum(nil)), n, ""
}

func (guardedFimSource) Signature(path string) (string, string) {
	f, _, refused := openGuardedPath(path, false)
	if refused != "" {
		return "not_checked", ""
	}
	defer f.Close()
	status := execSignature(f)
	if status != "signed" {
		return status, ""
	}
	return status, execPublisher(f)
}

func platformFimSource() fimSource { return guardedFimSource{} }
