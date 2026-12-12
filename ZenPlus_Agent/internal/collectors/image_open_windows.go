//go:build windows

package collectors

import (
	"encoding/hex"
	"io"
	"os"
	"strings"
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
// on a local fixed volume, never through a reparse point, and only when the
// opened handle's final path is the requested path (a junction or symbolic
// link in a parent folder would change it). Everything after this reads the
// returned handle; the path is not used again.
func openExecImage(path string) (*os.File, string) {
	if !execImagePathAllowed(path) {
		return nil, imageNotLocal
	}
	root, err := windows.UTF16PtrFromString(path[:3])
	if err != nil || windows.GetDriveType(root) != windows.DRIVE_FIXED {
		return nil, imageNotLocal
	}
	name, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, imageNotLocal
	}
	h, err := windows.CreateFile(name, windows.GENERIC_READ,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil,
		windows.OPEN_EXISTING, windows.FILE_FLAG_OPEN_REPARSE_POINT|windows.FILE_FLAG_SEQUENTIAL_SCAN, 0)
	if err != nil {
		return nil, "unavailable"
	}
	keep := false
	defer func() {
		if !keep {
			windows.CloseHandle(h)
		}
	}()
	if t, err := windows.GetFileType(h); err != nil || t != windows.FILE_TYPE_DISK {
		return nil, "not_a_file"
	}
	var info windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &info); err != nil {
		return nil, "unavailable"
	}
	if info.FileAttributes&(windows.FILE_ATTRIBUTE_REPARSE_POINT|fileAttributeDevice) != 0 {
		return nil, imageNotLocal
	}
	if info.FileAttributes&windows.FILE_ATTRIBUTE_DIRECTORY != 0 {
		return nil, "not_a_file"
	}
	buf := make([]uint16, execMaxPathBytes+16)
	n, err := windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), volumeNameDOS)
	if err != nil || n == 0 || int(n) >= len(buf) {
		return nil, "unavailable"
	}
	final := strings.TrimPrefix(windows.UTF16ToString(buf[:n]), `\\?\`)
	if !strings.EqualFold(final, path) && !strings.EqualFold(final, longPath(name, path)) {
		// Short (8.3) names are expanded first; a junction or symbolic link
		// keeps its own name there, so a redirection still differs.
		return nil, imageNotLocal
	}
	keep = true
	return os.NewFile(uintptr(h), path), ""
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
