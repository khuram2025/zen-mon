//go:build !windows

package collectors

import (
	"os"
	"syscall"
)

// openExecImage outside Windows (tests and the Linux build): never follows a
// symbolic link and opens regular files only. The record itself is Windows
// only.
func openExecImage(path string) (*os.File, string) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, imageNotFound
		}
		return nil, "unavailable"
	}
	if info, err := f.Stat(); err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, "not_a_file"
	}
	return f, ""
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
