//go:build windows

package collectors

import (
	"encoding/hex"
	"errors"
	"io"
	"os"
	"strings"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	volumeNameDOS        = 0x0
	fileAttributeDevice  = 0x40
	catalogHashBufferLen = 100
)

var (
	modWintrust                        = windows.NewLazySystemDLL("wintrust.dll")
	procCryptCATAdminAcquireContext2   = modWintrust.NewProc("CryptCATAdminAcquireContext2")
	procCryptCATAdminCalcHashFromFile2 = modWintrust.NewProc("CryptCATAdminCalcHashFromFileHandle2")
	procCryptCATAdminEnumCatalog       = modWintrust.NewProc("CryptCATAdminEnumCatalogFromHash")
	procCryptCATCatalogInfoFromContext = modWintrust.NewProc("CryptCATCatalogInfoFromContext")
	procCryptCATAdminReleaseCatalog    = modWintrust.NewProc("CryptCATAdminReleaseCatalogContext")
	procCryptCATAdminReleaseContext    = modWintrust.NewProc("CryptCATAdminReleaseContext")
)

// openExecImage opens an image for reading only after execImagePathAllowed,
// on a local fixed volume, and never through a reparse point anywhere on the
// path: every parent folder is opened first, from the volume root down,
// without following a reparse point, refused when it is one, and held
// without FILE_SHARE_DELETE until the image is open, so no folder on the
// path can be renamed or replaced by a junction while it is walked. The
// image itself is opened the same way and its final path must equal the
// requested one (8.3 names expanded). Everything after this reads the
// returned handle; the path is not used again.
func openExecImage(path string) (*os.File, string) {
	f, _, refused := openGuardedPath(path, false)
	return f, refused
}

// openGuardedPath is openExecImage's walk; with allowDir the last component
// may also be a directory (the file check reports which it is).
func openGuardedPath(path string, allowDir bool) (*os.File, bool, string) {
	if !execImagePathAllowed(path) {
		return nil, false, imageNotLocal
	}
	root, err := windows.UTF16PtrFromString(path[:3])
	if err != nil || windows.GetDriveType(root) != windows.DRIVE_FIXED {
		return nil, false, imageNotLocal
	}
	parts := strings.Split(path[3:], `\`)
	if len(parts) > execMaxPathDepth {
		return nil, false, imageNotLocal
	}
	var held []windows.Handle
	defer func() {
		for _, h := range held {
			windows.CloseHandle(h)
		}
	}()
	for i := range parts[:len(parts)-1] {
		dir := path[:3] + strings.Join(parts[:i+1], `\`)
		h, _, refused := openPathComponent(dir, componentDir)
		if refused != "" {
			return nil, false, refused
		}
		held = append(held, h)
	}
	last := componentFile
	if allowDir {
		last = componentAny
	}
	h, isDir, refused := openPathComponent(path, last)
	if refused != "" {
		return nil, false, refused
	}
	keep := false
	defer func() {
		if !keep {
			windows.CloseHandle(h)
		}
	}()
	if t, err := windows.GetFileType(h); err != nil || t != windows.FILE_TYPE_DISK {
		return nil, false, "not_a_file"
	}
	name, _ := windows.UTF16PtrFromString(path)
	buf := make([]uint16, execMaxPathBytes+16)
	n, err := windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), volumeNameDOS)
	if err != nil || n == 0 || int(n) >= len(buf) {
		return nil, false, "unavailable"
	}
	final := strings.TrimPrefix(windows.UTF16ToString(buf[:n]), `\\?\`)
	if !strings.EqualFold(final, path) && !strings.EqualFold(final, longPath(name, path)) {
		return nil, false, imageNotLocal
	}
	keep = true
	return os.NewFile(uintptr(h), path), isDir, ""
}

const (
	componentDir = iota
	componentFile
	componentAny
)

// openPathComponent opens one folder (held, listing access so its sharing
// mode applies: no FILE_SHARE_DELETE, so it cannot be renamed or removed
// while held) or the image (read, shared fully: the agent never blocks an
// update or a delete; a change while it is read is caught by the identity
// check after reading). A reparse point or device is refused.
//
// componentAny (the file check's last component) opens a file or a folder:
// read access (which for a folder is listing, plus READ_CONTROL for its
// owner), shared fully, with backup semantics so a folder can be opened at
// all (the agent never enables the backup privilege, so ACLs still apply).
func openPathComponent(p string, mode int) (windows.Handle, bool, string) {
	name, err := windows.UTF16PtrFromString(p)
	if err != nil {
		return 0, false, imageNotLocal
	}
	access := uint32(windows.GENERIC_READ)
	share := uint32(windows.FILE_SHARE_READ | windows.FILE_SHARE_WRITE | windows.FILE_SHARE_DELETE)
	flags := uint32(windows.FILE_FLAG_OPEN_REPARSE_POINT | windows.FILE_FLAG_SEQUENTIAL_SCAN)
	switch mode {
	case componentDir:
		access = windows.FILE_LIST_DIRECTORY | windows.FILE_READ_ATTRIBUTES | windows.SYNCHRONIZE
		share = windows.FILE_SHARE_READ | windows.FILE_SHARE_WRITE
		flags = windows.FILE_FLAG_OPEN_REPARSE_POINT | windows.FILE_FLAG_BACKUP_SEMANTICS
	case componentAny:
		flags |= windows.FILE_FLAG_BACKUP_SEMANTICS
	}
	h, err := windows.CreateFile(name, access, share, nil, windows.OPEN_EXISTING, flags, 0)
	if err != nil {
		if errors.Is(err, windows.ERROR_FILE_NOT_FOUND) || errors.Is(err, windows.ERROR_PATH_NOT_FOUND) {
			return 0, false, imageNotFound
		}
		if errors.Is(err, windows.ERROR_ACCESS_DENIED) || errors.Is(err, windows.ERROR_SHARING_VIOLATION) {
			return 0, false, imageDenied
		}
		return 0, false, "unavailable"
	}
	var info windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &info); err != nil {
		windows.CloseHandle(h)
		return 0, false, "unavailable"
	}
	isDir := info.FileAttributes&windows.FILE_ATTRIBUTE_DIRECTORY != 0
	switch {
	case info.FileAttributes&(windows.FILE_ATTRIBUTE_REPARSE_POINT|fileAttributeDevice) != 0:
		windows.CloseHandle(h)
		return 0, false, imageNotLocal
	case mode == componentDir && !isDir, mode == componentFile && isDir:
		windows.CloseHandle(h)
		return 0, false, "not_a_file"
	}
	return h, isDir, ""
}

type fileBasicInfo struct {
	CreationTime, LastAccessTime, LastWriteTime, ChangeTime int64
	FileAttributes                                          uint32
	_                                                       uint32
}

// identityOf is what a cached hash is tied to: volume serial, file ID, size,
// last-write and change time, and the file's USN where the volume keeps a
// change journal (it advances on every write and cannot be set back).
func identityOf(f *os.File) (imageIdentity, error) {
	h := windows.Handle(f.Fd())
	var info windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &info); err != nil {
		return imageIdentity{}, err
	}
	var basic fileBasicInfo
	if err := windows.GetFileInformationByHandleEx(h, windows.FileBasicInfo, (*byte)(unsafe.Pointer(&basic)), uint32(unsafe.Sizeof(basic))); err != nil {
		return imageIdentity{}, err
	}
	return imageIdentity{
		volume: uint64(info.VolumeSerialNumber),
		file:   uint64(info.FileIndexHigh)<<32 | uint64(info.FileIndexLow),
		size:   int64(info.FileSizeHigh)<<32 | int64(info.FileSizeLow),
		mtime:  basic.LastWriteTime,
		ctime:  basic.ChangeTime,
		usn:    fileUSN(h),
	}, nil
}

func fileUSN(h windows.Handle) int64 {
	buf := make([]byte, 1024)
	var n uint32
	if err := windows.DeviceIoControl(h, windows.FSCTL_READ_FILE_USN_DATA, nil, 0, &buf[0], uint32(len(buf)), &n, nil); err != nil || n < 8 {
		return 0
	}
	major := *(*uint16)(unsafe.Pointer(&buf[4]))
	off := map[uint16]uint32{2: 24, 3: 40}[major] // USN_RECORD_V2 / V3 (128-bit file IDs, ReFS)
	if off == 0 || n < off+8 {
		return 0
	}
	return *(*int64)(unsafe.Pointer(&buf[off]))
}

func longPath(name *uint16, path string) string {
	buf := make([]uint16, execMaxPathBytes+16)
	n, err := windows.GetLongPathName(name, &buf[0], uint32(len(buf)))
	if err != nil || n == 0 || int(n) >= len(buf) {
		return path
	}
	return windows.UTF16ToString(buf[:n])
}

// execSignature is the image's Authenticode status, checked offline (no
// revocation, no network retrieval): the embedded signature first, else the
// system catalogs (most Windows binaries are catalog-signed).
func execSignature(f *os.File) string {
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return "error"
	}
	fi := windows.WinTrustFileInfo{File: windows.Handle(f.Fd())}
	fi.Size = uint32(unsafe.Sizeof(fi))
	status := signatureStatus(verifyTrust(windows.WTD_CHOICE_FILE, unsafe.Pointer(&fi)))
	if status != "unsigned" {
		return status
	}
	if catalog := catalogSignature(f); catalog != "" {
		return catalog
	}
	return "unsigned"
}

func verifyTrust(choice uint32, info unsafe.Pointer) uint32 {
	data := windows.WinTrustData{
		UIChoice:                        windows.WTD_UI_NONE,
		RevocationChecks:                windows.WTD_REVOKE_NONE,
		UnionChoice:                     choice,
		StateAction:                     windows.WTD_STATEACTION_VERIFY,
		FileOrCatalogOrBlobOrSgnrOrCert: info,
		ProvFlags:                       windows.WTD_CACHE_ONLY_URL_RETRIEVAL | windows.WTD_REVOCATION_CHECK_NONE,
	}
	data.Size = uint32(unsafe.Sizeof(data))
	err := windows.WinVerifyTrustEx(windows.InvalidHWND, &windows.WINTRUST_ACTION_GENERIC_VERIFY_V2, &data)
	data.StateAction = windows.WTD_STATEACTION_CLOSE
	_ = windows.WinVerifyTrustEx(windows.InvalidHWND, &windows.WINTRUST_ACTION_GENERIC_VERIFY_V2, &data)
	if err == nil {
		return 0
	}
	if errno, ok := err.(windows.Errno); ok {
		return uint32(errno)
	}
	return 0xFFFFFFFF
}

type catalogInfo struct {
	Size        uint32
	CatalogFile [windows.MAX_PATH]uint16
}

type winTrustCatalogInfo struct {
	Size                   uint32
	CatalogVersion         uint32
	CatalogFilePath        *uint16
	MemberTag              *uint16
	MemberFilePath         *uint16
	MemberFile             windows.Handle
	CalculatedFileHash     *byte
	CalculatedFileHashSize uint32
	CatalogContext         uintptr
	CatAdmin               windows.Handle
}

// catalogSignature verifies the image against the system catalogs: ""
// when no catalog lists it, else "signed_catalog" or the failure state.
func catalogSignature(f *os.File) string {
	if procCryptCATAdminAcquireContext2.Find() != nil {
		return ""
	}
	alg, _ := windows.UTF16PtrFromString("SHA256")
	var admin windows.Handle
	if r, _, _ := procCryptCATAdminAcquireContext2.Call(uintptr(unsafe.Pointer(&admin)), 0, uintptr(unsafe.Pointer(alg)), 0, 0); r == 0 {
		return ""
	}
	defer procCryptCATAdminReleaseContext.Call(uintptr(admin), 0)
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return ""
	}
	hash := make([]byte, catalogHashBufferLen)
	size := uint32(len(hash))
	if r, _, _ := procCryptCATAdminCalcHashFromFile2.Call(uintptr(admin), f.Fd(), uintptr(unsafe.Pointer(&size)), uintptr(unsafe.Pointer(&hash[0])), 0); r == 0 || size == 0 || size > uint32(len(hash)) {
		return ""
	}
	hash = hash[:size]
	catalog, _, _ := procCryptCATAdminEnumCatalog.Call(uintptr(admin), uintptr(unsafe.Pointer(&hash[0])), uintptr(size), 0, 0)
	if catalog == 0 {
		return ""
	}
	defer procCryptCATAdminReleaseCatalog.Call(uintptr(admin), catalog, 0)
	var ci catalogInfo
	ci.Size = uint32(unsafe.Sizeof(ci))
	if r, _, _ := procCryptCATCatalogInfoFromContext.Call(catalog, uintptr(unsafe.Pointer(&ci)), 0); r == 0 {
		return ""
	}
	tag, _ := windows.UTF16PtrFromString(strings.ToUpper(hex.EncodeToString(hash)))
	info := winTrustCatalogInfo{
		CatalogFilePath: &ci.CatalogFile[0], MemberTag: tag, MemberFile: windows.Handle(f.Fd()),
		CalculatedFileHash: &hash[0], CalculatedFileHashSize: size, CatAdmin: admin,
	}
	info.Size = uint32(unsafe.Sizeof(info))
	status := signatureStatus(verifyTrust(windows.WTD_CHOICE_CATALOG, unsafe.Pointer(&info)))
	if status == "signed" {
		return "signed_catalog"
	}
	return status
}

// fileCreatedOwner: the creation time and the owner (DOMAIN\name, else the
// SID; the name lookup may ask a domain controller, so it is bounded to 3 s
// and the SID is reported when it does not answer). Read from the handle.
func fileCreatedOwner(f *os.File) (time.Time, string) {
	h := windows.Handle(f.Fd())
	var created time.Time
	var info windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &info); err == nil {
		created = time.Unix(0, info.CreationTime.Nanoseconds()).UTC()
	}
	sd, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		return created, ""
	}
	owner, _, err := sd.Owner()
	if err != nil || owner == nil {
		return created, ""
	}
	sid := owner.String()
	named := make(chan string, 1)
	go func() {
		account, domain, _, err := owner.LookupAccount("")
		switch {
		case err != nil || account == "":
			named <- ""
		case domain != "":
			named <- domain + `\` + account
		default:
			named <- account
		}
	}()
	select {
	case n := <-named:
		if n != "" {
			return created, n
		}
	case <-time.After(3 * time.Second):
	}
	return created, sid
}
