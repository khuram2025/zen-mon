package collectors

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"zenplus-agent/internal/config"
)

func TestFileCheckAllowList(t *testing.T) {
	local := config.FileCheckConfig{Allow: []string{`C:\inetpub`, `D:\Apps\`}, Deny: []string{`C:\inetpub\secret`}}
	for path, want := range map[string]bool{
		`C:\inetpub\wwwroot\x.aspx`: true,
		`c:\INETPUB\x`:              true,
		`C:\inetpubX\x`:             false, // a folder boundary, not a string prefix
		`C:\inetpub\secret\k.txt`:   false,
		`D:\Apps\tool.exe`:          true,
		`C:\Windows\cmd.exe`:        false,
	} {
		if got := fileCheckAllowed(path, local); got != want {
			t.Errorf("%s = %v, want %v", path, got, want)
		}
	}
	if !fileCheckAllowed(`C:\anything`, config.FileCheckConfig{}) {
		t.Fatal("an empty allow list allows every path")
	}
}

func TestCheckFilesStates(t *testing.T) {
	got := CheckFiles(context.Background(), []string{`\\srv\share\x.exe`, `C:\x.exe:ads`, `relative.exe`, `C:\x*.exe`}, FileCheckHashes{}, config.FileCheckConfig{})
	for _, r := range got {
		if r.State != FileCouldNotCheck || r.CheckedAt == "" {
			t.Fatalf("%s = %+v", r.Path, r)
		}
	}
	many := make([]string, FileCheckMaxPaths+2)
	for i := range many {
		many[i] = `C:\x.exe`
	}
	got = CheckFiles(context.Background(), many, FileCheckHashes{}, config.FileCheckConfig{Deny: []string{`C:\`}})
	if len(got) != len(many) || got[FileCheckMaxPaths].Reason != "limit: too many paths" {
		t.Fatal("paths over the limit are answered, never dropped")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if r := CheckFiles(ctx, []string{`C:\x.exe`}, FileCheckHashes{}, config.FileCheckConfig{})[0]; r.State != FileCouldNotCheck {
		t.Fatalf("a check out of time could not check, never not_found: %s", r.State)
	}
}

// Off Windows the guard refuses every non-drive path, so the file states are
// exercised through checkOneFile directly (Windows: image_open_windows_test).
func TestCheckOneFileStates(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "x.exe")
	if err := os.WriteFile(p, []byte("harmless"), 0o600); err != nil {
		t.Fatal(err)
	}
	budget := int64(fileCheckBudget)
	check := func(path string, extra FileCheckHashes) FileCheckResult {
		var r FileCheckResult
		checkOneFile(path, extra, &r, &budget)
		return r
	}
	r := check(p, FileCheckHashes{})
	if r.State != FileFound || r.Kind != "file" || r.SHA256 == "" || r.Size == nil || *r.Size != 8 || r.Modified == "" || r.Owner == "" {
		t.Fatalf("found = %+v", r)
	}
	if r.SHA1 != "" || r.MD5 != "" {
		t.Fatal("SHA-1 and MD5 only when asked")
	}
	r = check(p, FileCheckHashes{SHA1: true, MD5: true})
	if len(r.SHA1) != 40 || len(r.MD5) != 32 {
		t.Fatalf("digests = %+v", r)
	}
	empty := filepath.Join(dir, "empty.txt")
	if err := os.WriteFile(empty, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	r = check(empty, FileCheckHashes{})
	if r.State != FileFound || r.Size == nil || *r.Size != 0 || r.SHA256 != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" {
		t.Fatalf("a zero-byte file is found with size 0: %+v", r)
	}
	if r := check(filepath.Join(dir, "gone.exe"), FileCheckHashes{}); r.State != FileNotFound {
		t.Fatalf("gone = %+v", r)
	}
	if r := check(filepath.Join(dir, "nofolder", "x.exe"), FileCheckHashes{}); r.State != FileNotFound {
		t.Fatalf("missing folder = %+v", r)
	}
	r = check(dir, FileCheckHashes{})
	if r.State != FileFound || r.Kind != "directory" || r.Size != nil || r.SHA256 != "" {
		t.Fatalf("a directory = %+v", r)
	}
	if runtime.GOOS != "windows" {
		if err := os.Symlink(p, filepath.Join(dir, "link.exe")); err == nil {
			if r := check(filepath.Join(dir, "link.exe"), FileCheckHashes{}); r.State == FileFound || r.SHA256 != "" {
				t.Fatalf("a link is never followed: %+v", r)
			}
		}
		locked := filepath.Join(dir, "locked")
		if err := os.WriteFile(locked, []byte("x"), 0o000); err == nil && os.Getuid() != 0 {
			if r := check(locked, FileCheckHashes{}); r.State != FileCouldNotCheck || r.Reason != "access denied" {
				t.Fatalf("access denied = %+v", r)
			}
		}
	}
}
