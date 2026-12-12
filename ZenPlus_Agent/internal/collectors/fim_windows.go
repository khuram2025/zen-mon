//go:build windows

package collectors

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"os"
	"strings"
	"sync"
	"time"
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
// per folder, overlapped I/O). The folder is first opened through the guarded
// handle, and the watch handle must be the same folder (volume and file ID),
// so a link swapped in between is refused.
//
// Watch returns only once every folder's first change request is armed: from
// then on Windows records every change to the folder, also between two
// requests, so nothing after Watch is missed (the engine rescans each folder
// after Watch). An overflow (a completion with no records) asks for a rescan.
// A watch that fails (the folder was removed, the volume went away) closes its
// handle and is re-armed by a later Drain once the folder can be opened again,
// with a rescan; a folder that cannot be watched is rescanned every
// fimUnwatchedRescan instead.
type dirWatcher struct {
	mu      sync.Mutex
	watches []*dirWatch
	failed  map[string]*failedWatch
	notices []fimNotice
	rescan  []string
}

type dirWatch struct {
	root      string
	recursive bool
	handle    windows.Handle
	event     windows.Handle
	ov        windows.Overlapped
	buf       []byte
	closing   bool
	stopped   chan struct{}
}

type failedWatch struct {
	root      config.FileIntegrityPath
	rescanned time.Time
}

const fimNotifyMask = windows.FILE_NOTIFY_CHANGE_FILE_NAME | windows.FILE_NOTIFY_CHANGE_DIR_NAME |
	windows.FILE_NOTIFY_CHANGE_SIZE | windows.FILE_NOTIFY_CHANGE_LAST_WRITE |
	windows.FILE_NOTIFY_CHANGE_CREATION | windows.FILE_NOTIFY_CHANGE_SECURITY

const fimUnwatchedRescan = 5 * time.Minute

func platformFimWatcher() fimWatcher { return &dirWatcher{} }

// platformIISConfigDir: %windir%\System32\inetsrv\config (IIS's
// applicationHost.config); readIIS reports "not_installed" when it is absent.
func platformIISConfigDir() string {
	sys, err := windows.GetSystemDirectory()
	if err != nil || sys == "" {
		return ""
	}
	return strings.TrimRight(sys, `\`) + `\inetsrv\config`
}

func (w *dirWatcher) Watch(roots []config.FileIntegrityPath) {
	w.Close()
	w.mu.Lock()
	defer w.mu.Unlock()
	w.failed = map[string]*failedWatch{}
	now := time.Now()
	for _, r := range roots {
		if !w.startLocked(r) {
			// Compared on rescans only, until a Drain can arm it.
			w.failed[fimKey(r.Path)] = &failedWatch{root: r, rescanned: now}
		}
	}
}

// startLocked opens the folder and arms its first request; false when it
// cannot be watched now.
func (w *dirWatcher) startLocked(r config.FileIntegrityPath) bool {
	h, ok := openWatchHandle(r.Path)
	if !ok {
		return false
	}
	ev, err := windows.CreateEvent(nil, 1, 0, nil)
	if err != nil {
		windows.CloseHandle(h)
		return false
	}
	dw := &dirWatch{root: r.Path, recursive: r.Recursive, handle: h, event: ev,
		buf: make([]byte, 64*1024), stopped: make(chan struct{})}
	if !dw.arm() {
		windows.CloseHandle(h)
		windows.CloseHandle(ev)
		return false
	}
	w.watches = append(w.watches, dw)
	go w.run(dw)
	return true
}

// arm issues the next change request; when it returns true the request is
// pending (armed) or already complete.
func (dw *dirWatch) arm() bool {
	windows.ResetEvent(dw.event)
	dw.ov = windows.Overlapped{HEvent: dw.event}
	err := windows.ReadDirectoryChanges(dw.handle, &dw.buf[0], uint32(len(dw.buf)), dw.recursive, fimNotifyMask,
		nil, &dw.ov, 0)
	return err == nil || err == windows.ERROR_IO_PENDING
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
		windows.FILE_FLAG_BACKUP_SEMANTICS|windows.FILE_FLAG_OPEN_REPARSE_POINT|windows.FILE_FLAG_OVERLAPPED, 0)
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

// run owns the watch's handles: it closes them when it stops, cancelled by
// Close or because the folder failed.
func (w *dirWatcher) run(dw *dirWatch) {
	defer close(dw.stopped)
	defer windows.CloseHandle(dw.event)
	defer windows.CloseHandle(dw.handle)
	for {
		var n uint32
		err := windows.GetOverlappedResult(dw.handle, &dw.ov, &n, true)
		w.mu.Lock()
		if dw.closing {
			w.mu.Unlock()
			return
		}
		if err != nil {
			w.lostLocked(dw) // the folder was removed or its volume went away
			w.mu.Unlock()
			return
		}
		w.recordLocked(dw, n)
		// Changes made before the next request is armed are kept by Windows
		// for this handle and returned by it. Armed under the lock, so Close
		// (which cancels under it) never misses a request it must cancel.
		if !dw.arm() {
			w.lostLocked(dw)
			w.mu.Unlock()
			return
		}
		w.mu.Unlock()
	}
}

func (w *dirWatcher) lostLocked(dw *dirWatch) {
	for i, x := range w.watches {
		if x == dw {
			w.watches = append(w.watches[:i], w.watches[i+1:]...)
			break
		}
	}
	w.rescan = append(w.rescan, dw.root)
	if w.failed == nil {
		w.failed = map[string]*failedWatch{}
	}
	w.failed[fimKey(dw.root)] = &failedWatch{root: config.FileIntegrityPath{Path: dw.root, Recursive: dw.recursive},
		rescanned: time.Now()}
}

func (w *dirWatcher) recordLocked(dw *dirWatch, n uint32) {
	if n == 0 {
		w.rescan = append(w.rescan, dw.root) // the buffer overflowed
		return
	}
	buf := dw.buf
	for off := uint32(0); off+12 <= n; {
		next := binary.LittleEndian.Uint32(buf[off:])
		action := binary.LittleEndian.Uint32(buf[off+4:])
		nameLen := binary.LittleEndian.Uint32(buf[off+8:])
		if off+12+nameLen > n {
			break
		}
		rel := windows.UTF16ToString(unsafe.Slice((*uint16)(unsafe.Pointer(&buf[off+12])), nameLen/2))
		if rel != "" && !strings.Contains(rel, ":") && len(w.notices) < fimMaxDirty {
			n := fimNotice{path: dw.root + `\` + rel}
			switch action {
			case windows.FILE_ACTION_ADDED, windows.FILE_ACTION_RENAMED_NEW_NAME:
				n.action = fimNoticeAdded
			case windows.FILE_ACTION_RENAMED_OLD_NAME:
				n.action = fimNoticeRenamedAway
			}
			w.notices = append(w.notices, n)
		} else if len(w.notices) >= fimMaxDirty {
			w.rescan = append(w.rescan, dw.root)
		}
		if next == 0 {
			break
		}
		off += next
	}
}

// Drain returns what changed, after re-arming failed watches: a folder armed
// again is rescanned (what changed while it was not watched), one still not
// watchable is rescanned every fimUnwatchedRescan.
func (w *dirWatcher) Drain() ([]fimNotice, []string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	now := time.Now()
	for k, f := range w.failed {
		if w.startLocked(f.root) {
			delete(w.failed, k)
			w.rescan = append(w.rescan, f.root.Path)
		} else if now.Sub(f.rescanned) >= fimUnwatchedRescan {
			f.rescanned = now
			w.rescan = append(w.rescan, f.root.Path)
		}
	}
	p, r := w.notices, w.rescan
	w.notices, w.rescan = nil, nil
	return p, r
}

func (w *dirWatcher) Close() {
	w.mu.Lock()
	watches := w.watches
	w.watches = nil
	w.failed = nil
	for _, dw := range watches {
		dw.closing = true
		windows.CancelIoEx(dw.handle, &dw.ov) // completes the pending request; run closes the handles
	}
	w.mu.Unlock()
	for _, dw := range watches {
		<-dw.stopped
	}
}
