//go:build !windows

package collectors

import (
	"os"
	"strconv"
	"syscall"
	"time"
)

// openExecImage outside Windows (tests and the Linux build): never follows a
// symbolic link and opens regular files only. The record itself is Windows
// only.
func openExecImage(path string) (*os.File, string) {
	f, _, refused := openGuardedPath(path, false)
	return f, refused
}

func openGuardedPath(path string, allowDir bool) (*os.File, bool, string) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		switch {
		case os.IsNotExist(err):
			return nil, false, imageNotFound
		case os.IsPermission(err):
			return nil, false, imageDenied
		}
		return nil, false, "unavailable"
	}
	info, err := f.Stat()
	isDir := err == nil && info.IsDir()
	if err != nil || !(info.Mode().IsRegular() || allowDir && isDir) {
		f.Close()
		return nil, false, "not_a_file"
	}
	return f, isDir, ""
}

// fileCreatedOwner outside Windows: creation time is not reported; the owner
// is the numeric user id (tests only).
func fileCreatedOwner(f *os.File) (time.Time, string) {
	if info, err := f.Stat(); err == nil {
		if st, ok := info.Sys().(*syscall.Stat_t); ok {
			return time.Time{}, "uid:" + strconv.FormatUint(uint64(st.Uid), 10)
		}
	}
	return time.Time{}, ""
}

func execSignature(*os.File) string { return "not_checked" }

// identityOf outside Windows: device, inode, size, modification and status
// change times.
func identityOf(f *os.File) (imageIdentity, error) {
	info, err := f.Stat()
	if err != nil {
		return imageIdentity{}, err
	}
	id := imageIdentity{size: info.Size(), mtime: info.ModTime().UnixNano()}
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		id.volume, id.file = uint64(st.Dev), uint64(st.Ino)
		id.ctime = statChangeTime(st)
	}
	return id, nil
}
