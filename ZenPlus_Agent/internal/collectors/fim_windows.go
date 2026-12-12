//go:build windows

package collectors

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"os"
	"strings"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"

	"zenplus-agent/internal/config"
)

// fimSecurity: a short digest of the owner and DACL (as SDDL) and the owner
// SID, read from the open handle. No account name lookup (a domain
// controller round trip per file).
func fimSecurity(f *os.File) (string, string) {
	sd, err := windows.GetSecurityInfo(windows.Handle(f.Fd()), windows.SE_FILE_OBJECT,
		windows.OWNER_SECURITY_INFORMATION|windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return "", ""
	}
	owner := ""
	if sid, _, err := sd.Owner(); err == nil && sid != nil {
		owner = sid.String()
	}
	sum := sha256.Sum256([]byte(sd.String()))
	return hex.EncodeToString(sum[:8]), owner
}

var (
	modCrypt32           = windows.NewLazySystemDLL("crypt32.dll")
	procCryptMsgGetParam = modCrypt32.NewProc("CryptMsgGetParam")
	procCryptMsgClose    = modCrypt32.NewProc("CryptMsgClose")
)

const (
	cmsgSignerCertInfoParam = 7
	peMaxCertificateBytes   = 1 << 20
)

// execPublisher names the signer of an embedded Authenticode signature (the
// certificate's simple display name), read from the open handle: the PE
// security directory gives the PKCS #7 blob, which CryptQueryObject parses
// from memory. "" when the file has no embedded signature (catalog-signed
// system files included) or it cannot be read. Only called after
// execSignature reported "signed".
func execPublisher(f *os.File) string {
	blob := peCertificate(f)
	if len(blob) == 0 {
		return ""
	}
	data := windows.CryptDataBlob{Size: uint32(len(blob)), Data: &blob[0]}
	var enc, contentType, format uint32
	var store, msg windows.Handle
	if err := windows.CryptQueryObject(windows.CERT_QUERY_OBJECT_BLOB, unsafe.Pointer(&data),
		windows.CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED, windows.CERT_QUERY_FORMAT_FLAG_BINARY, 0,
		&enc, &contentType, &format, &store, &msg, nil); err != nil {
		return ""
	}
	defer windows.CertCloseStore(store, 0)
	defer procCryptMsgClose.Call(uintptr(msg))
	var size uint32
	if r, _, _ := procCryptMsgGetParam.Call(uintptr(msg), cmsgSignerCertInfoParam, 0, 0, uintptr(unsafe.Pointer(&size))); r == 0 || size == 0 || size > 64*1024 {
		return ""
	}
	buf := make([]byte, size)
	if r, _, _ := procCryptMsgGetParam.Call(uintptr(msg), cmsgSignerCertInfoParam, 0, uintptr(unsafe.Pointer(&buf[0])), uintptr(unsafe.Pointer(&size))); r == 0 {
		return ""
	}
	cert, err := windows.CertFindCertificateInStore(store, windows.X509_ASN_ENCODING|windows.PKCS_7_ASN_ENCODING, 0,
		windows.CERT_FIND_SUBJECT_CERT, unsafe.Pointer(&buf[0]), nil)
	if err != nil || cert == nil {
		return ""
	}
	defer windows.CertFreeCertificateContext(cert)
	name := make([]uint16, 256)
	n := windows.CertGetNameString(cert, windows.CERT_NAME_SIMPLE_DISPLAY_TYPE, 0, nil, &name[0], uint32(len(name)))
	if n <= 1 {
		return ""
	}
	return windows.UTF16ToString(name[:n])
}

// peCertificate reads the first WIN_CERTIFICATE (PKCS #7 signed data) of a
// PE file through its handle; nil when there is none.
func peCertificate(f *os.File) []byte {
	read := func(off int64, n int) []byte {
		b := make([]byte, n)
		if _, err := f.ReadAt(b, off); err != nil {
			return nil
		}
		return b
	}
	dos := read(0, 64)
	if dos == nil || dos[0] != 'M' || dos[1] != 'Z' {
		return nil
	}
	pe := int64(binary.LittleEndian.Uint32(dos[0x3c:]))
	hdr := read(pe, 24+2)
	if hdr == nil || string(hdr[:4]) != "PE\x00\x00" {
		return nil
	}
	var dirs int64
	switch binary.LittleEndian.Uint16(hdr[24:]) {
	case 0x10b:
		dirs = pe + 24 + 96
	case 0x20b:
		dirs = pe + 24 + 112
	default:
		return nil
	}
	sec := read(dirs+4*8, 8) // IMAGE_DIRECTORY_ENTRY_SECURITY: a file offset, not an RVA
	if sec == nil {
		return nil
	}
	off, size := int64(binary.LittleEndian.Uint32(sec)), binary.LittleEndian.Uint32(sec[4:])
	if off == 0 || size < 8 || size > peMaxCertificateBytes {
		return nil
	}
	head := read(off, 8)
	if head == nil || binary.LittleEndian.Uint16(head[6:]) != 0x0002 { // WIN_CERT_TYPE_PKCS_SIGNED_DATA
		return nil
	}
	length := binary.LittleEndian.Uint32(head)
	if length < 8 || length > size {
		return nil
	}
	return read(off+8, int(length-8))
}

// dirWatcher watches each folder with ReadDirectoryChangesW (a 64 KiB buffer
// per folder). The folder is first opened through the guarded handle, and
// the watch handle must be the same folder (volume and file ID), so a link
// swapped in between is refused. An overflow (the call returns no records)
// or a lost handle asks for a rescan of the folder.
type dirWatcher struct {
	mu      sync.Mutex
	watches []*dirWatch
	paths   []string
	rescan  []string
}

type dirWatch struct {
	root    string
	handle  windows.Handle
	stopped chan struct{}
}

const fimNotifyMask = windows.FILE_NOTIFY_CHANGE_FILE_NAME | windows.FILE_NOTIFY_CHANGE_DIR_NAME |
	windows.FILE_NOTIFY_CHANGE_SIZE | windows.FILE_NOTIFY_CHANGE_LAST_WRITE |
	windows.FILE_NOTIFY_CHANGE_CREATION | windows.FILE_NOTIFY_CHANGE_SECURITY

func platformFimWatcher() fimWatcher { return &dirWatcher{} }

func (w *dirWatcher) Watch(roots []config.FileIntegrityPath) {
	w.Close()
	w.mu.Lock()
	defer w.mu.Unlock()
	for _, r := range roots {
		h, ok := openWatchHandle(r.Path)
		if !ok {
			w.rescan = append(w.rescan, r.Path) // compared on rescans only
			continue
		}
		dw := &dirWatch{root: r.Path, handle: h, stopped: make(chan struct{})}
		w.watches = append(w.watches, dw)
		go w.run(dw, r.Recursive)
	}
}

func openWatchHandle(root string) (windows.Handle, bool) {
	guarded, isDir, refused := openGuardedPath(root, true)
	if refused != "" || !isDir {
		return 0, false
	}
	defer guarded.Close()
	want, err := identityOf(guarded)
	if err != nil {
		return 0, false
	}
	name, err := windows.UTF16PtrFromString(root)
	if err != nil {
		return 0, false
	}
	h, err := windows.CreateFile(name, windows.FILE_LIST_DIRECTORY,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil, windows.OPEN_EXISTING,
		windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		return 0, false
	}
	var info windows.ByHandleFileInformation
	if windows.GetFileInformationByHandle(h, &info) != nil ||
		uint64(info.VolumeSerialNumber) != want.volume ||
		uint64(info.FileIndexHigh)<<32|uint64(info.FileIndexLow) != want.file {
		windows.CloseHandle(h)
		return 0, false
	}
	return h, true
}

func (w *dirWatcher) run(dw *dirWatch, recursive bool) {
	defer close(dw.stopped)
	h := dw.handle
	buf := make([]byte, 64*1024)
	for {
		var n uint32
		// Closing the handle (Close) completes a pending request: the call returns an error.
		err := windows.ReadDirectoryChanges(h, &buf[0], uint32(len(buf)), recursive, fimNotifyMask, &n, nil, 0)
		if err != nil {
			w.mu.Lock()
			if dw.handle != 0 { // not closed by us: the folder went away or failed
				w.rescan = append(w.rescan, dw.root)
			}
			w.mu.Unlock()
			return
		}
		w.mu.Lock()
		if n == 0 {
			w.rescan = append(w.rescan, dw.root) // the buffer overflowed
		} else {
			for off := uint32(0); off+12 <= n; {
				next := binary.LittleEndian.Uint32(buf[off:])
				nameLen := binary.LittleEndian.Uint32(buf[off+8:])
				if off+12+nameLen > n {
					break
				}
				rel := windows.UTF16ToString(unsafe.Slice((*uint16)(unsafe.Pointer(&buf[off+12])), nameLen/2))
				if rel != "" && !strings.Contains(rel, ":") && len(w.paths) < fimMaxDirty {
					w.paths = append(w.paths, dw.root+`\`+rel)
				} else if len(w.paths) >= fimMaxDirty {
					w.rescan = append(w.rescan, dw.root)
				}
				if next == 0 {
					break
				}
				off += next
			}
		}
		w.mu.Unlock()
	}
}

func (w *dirWatcher) Drain() ([]string, []string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	p, r := w.paths, w.rescan
	w.paths, w.rescan = nil, nil
	return p, r
}

func (w *dirWatcher) Close() {
	w.mu.Lock()
	watches := w.watches
	w.watches = nil
	for _, dw := range watches {
		h := dw.handle
		dw.handle = 0
		windows.CancelIoEx(h, nil)
		windows.CloseHandle(h) // completes the pending notification request
	}
	w.mu.Unlock()
	for _, dw := range watches {
		<-dw.stopped
	}
}
