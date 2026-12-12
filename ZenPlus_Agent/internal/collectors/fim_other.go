//go:build !windows

package collectors

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"strconv"
	"syscall"

	"zenplus-agent/internal/config"
)

// File integrity is Windows only (the capability is announced on Windows);
// these let the engine be tested elsewhere.

// fimSecurity outside Windows: a digest of the mode bits and owner ids, the
// owner as its uid.
func fimSecurity(f *os.File) (string, string) {
	info, err := f.Stat()
	if err != nil {
		return "", ""
	}
	owner := ""
	desc := fmt.Sprint(info.Mode().Perm())
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		owner = "uid:" + strconv.FormatUint(uint64(st.Uid), 10)
		desc += fmt.Sprint(":", st.Uid, ":", st.Gid)
	}
	sum := sha256.Sum256([]byte(desc))
	return hex.EncodeToString(sum[:8]), owner
}

func execPublisher(*os.File) string { return "" }

// noFimWatcher: no change notifications; folders are compared on rescans only.
type noFimWatcher struct{}

func (noFimWatcher) Watch([]config.FileIntegrityPath) {}
func (noFimWatcher) Drain() ([]fimNotice, []string)   { return nil, nil }
func (noFimWatcher) Close()                           {}
func platformFimWatcher() fimWatcher                  { return noFimWatcher{} }

// platformIISConfigDir: no IIS outside Windows.
func platformIISConfigDir() string { return "" }
