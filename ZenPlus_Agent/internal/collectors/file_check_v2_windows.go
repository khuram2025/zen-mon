//go:build windows

package collectors

import (
	"encoding/binary"
	"errors"
	"os"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

// listDirectory lists a folder through its open handle
// (FILE_ID_BOTH_DIR_INFO), never by name.
func listDirectory(f *os.File) ([]dirEntry, error) {
	h := windows.Handle(f.Fd())
	buf := make([]byte, 64*1024)
	class := uint32(windows.FileIdBothDirectoryRestartInfo)
	var out []dirEntry
	for len(out) < 100000 {
		err := windows.GetFileInformationByHandleEx(h, class, &buf[0], uint32(len(buf)))
		if errors.Is(err, windows.ERROR_NO_MORE_FILES) {
			return out, nil
		}
		if err != nil {
			return nil, err
		}
		class = windows.FileIdBothDirectoryInfo
		for off := 0; off+104 <= len(buf); {
			next := binary.LittleEndian.Uint32(buf[off:])
			attrs := binary.LittleEndian.Uint32(buf[off+56:])
			nameLen := int(binary.LittleEndian.Uint32(buf[off+60:]))
			if off+104+nameLen > len(buf) {
				break
			}
			name := windows.UTF16ToString(unsafe.Slice((*uint16)(unsafe.Pointer(&buf[off+104])), nameLen/2))
			if name != "." && name != ".." {
				out = append(out, dirEntry{name: name, reparse: attrs&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0})
			}
			if next == 0 {
				break
			}
			off += int(next)
		}
	}
	return out, nil
}

var registryValueTypes = map[uint32]string{
	registry.NONE: "none", registry.SZ: "string", registry.EXPAND_SZ: "expand_string", registry.BINARY: "binary",
	registry.DWORD: "dword", registry.DWORD_BIG_ENDIAN: "dword_big_endian", registry.LINK: "link",
	registry.MULTI_SZ: "multi_string", registry.QWORD: "qword",
}

func checkRegistryKey(root, sub, value string, r *RegistryResult) {
	base := registry.LOCAL_MACHINE
	if root == "HKU" {
		base = registry.USERS
	}
	k, err := registry.OpenKey(base, sub, registry.QUERY_VALUE|registry.ENUMERATE_SUB_KEYS|registry.WOW64_64KEY)
	if err != nil {
		switch {
		case errors.Is(err, registry.ErrNotExist):
			r.State = FileNotFound
		case errors.Is(err, windows.ERROR_ACCESS_DENIED):
			r.State, r.Reason = FileCouldNotCheck, "access denied"
		default:
			r.State, r.Reason = FileCouldNotCheck, "read failure: the key could not be opened"
		}
		return
	}
	defer k.Close()
	if st, err := k.Stat(); err == nil {
		subkeys, values := int(st.SubKeyCount), int(st.ValueCount)
		r.SubKeys, r.Values = &subkeys, &values
		r.LastWrite = st.ModTime().UTC().Format(time.RFC3339)
	}
	r.State = FileFound
	if value == "" {
		return
	}
	n, typ, err := k.GetValue(value, nil)
	switch {
	case errors.Is(err, registry.ErrNotExist):
		r.State, r.Reason = FileNotFound, "the key exists; the value does not"
	case err != nil && !errors.Is(err, windows.ERROR_MORE_DATA):
		r.State, r.Reason = FileCouldNotCheck, "read failure: the value could not be read"
	default:
		size := n
		r.ValueSize = &size
		r.ValueType = registryValueTypes[typ]
	}
}
