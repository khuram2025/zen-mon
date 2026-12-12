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
		return nil, "unavailable"
	}
	if info, err := f.Stat(); err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, "not_a_file"
	}
	return f, ""
}

func execSignature(*os.File) string { return "not_checked" }
