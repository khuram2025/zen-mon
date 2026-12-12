package collectors

import (
	"strings"
	"unicode/utf8"
)

// Image facts (hash, signature) are read only from a plain local path. The
// path comes from an event, so it is checked as text before anything touches
// the file system: only a drive-letter absolute path ("C:\dir\file.exe").
// UNC and device paths (\\server\share, \\?\, \\.\, \??\), alternate data
// streams (a colon after the drive), relative or "."/".." components,
// trailing dots or spaces (Win32 strips them, so two names reach one file)
// and wildcard or reserved characters are refused. The Windows opener then
// requires a local fixed volume, refuses reparse points and verifies the
// opened handle's final path (openExecImage).

const (
	imageNotLocal = "not_local"
	// imageNotFound: the volume answered that the file or a folder on its
	// path does not exist. The record reports it as unavailable; a file
	// check reports not_found (a definite answer, never a guess).
	imageNotFound = "not_found"
	// imageDenied: access denied or a sharing violation (the record reports
	// unavailable; a file check reports could_not_check, "access denied").
	imageDenied      = "denied"
	execMaxPathDepth = 64
)

// imageIdentity ties a cached hash and signature to one version of one file.
// A file replaced by another of equal size and modification time differs in
// file ID or change time (and USN, where the volume keeps a journal).
type imageIdentity struct {
	volume, file uint64
	size         int64
	mtime, ctime int64
	usn          int64
}

func execImagePathAllowed(p string) bool {
	if len(p) < 4 || len(p) > execMaxPathBytes || !utf8.ValidString(p) {
		return false
	}
	c := p[0]
	if !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')) || p[1] != ':' || p[2] != '\\' {
		return false
	}
	if strings.ContainsAny(p[2:], `:/*?"<>|`) {
		return false
	}
	for _, r := range p {
		if r < 0x20 || r == 0x7f {
			return false
		}
	}
	for _, part := range strings.Split(p[3:], `\`) {
		if part == "" || part == "." || part == ".." || strings.HasSuffix(part, ".") || strings.HasSuffix(part, " ") {
			return false
		}
	}
	return true
}

// signatureStatus maps WinVerifyTrust's result (an HRESULT) to the record's
// signature states. "unsigned" is only for "no signature"; any other failure
// is never reported as signed.
func signatureStatus(hr uint32) string {
	switch hr {
	case 0:
		return "signed"
	case 0x800B0100, 0x800B0003, 0x800B0001: // TRUST_E_NOSIGNATURE, SUBJECT_FORM_UNKNOWN, PROVIDER_UNKNOWN
		return "unsigned"
	case 0x80096010: // TRUST_E_BAD_DIGEST: the file changed after signing
		return "invalid"
	case 0x800B0101, 0x800B0109, 0x800B010A, 0x800B010C, 0x800B0111, 0x800B0004, 0x80096019:
		// expired, untrusted root, chain, revoked, explicitly distrusted,
		// subject not trusted, basic constraints
		return "untrusted"
	}
	return "error"
}
