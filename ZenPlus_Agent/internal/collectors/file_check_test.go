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
	got := CheckFiles(context.Background(), []string{`\\srv\share\x.exe`, `C:\x.exe:ads`, `relative.exe`}, config.FileCheckConfig{})
	for _, r := range got {
		if r.State != "refused" {
			t.Fatalf("%s = %s", r.Path, r.State)
		}
	}
	many := make([]string, FileCheckMaxPaths+2)
	for i := range many {
		many[i] = `C:\x.exe`
	}
	got = CheckFiles(context.Background(), many, config.FileCheckConfig{Deny: []string{`C:\`}})
	if len(got) != len(many) || got[FileCheckMaxPaths].Reason != "too many paths" {
		t.Fatal("paths over the limit are refused, never dropped")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if r := CheckFiles(ctx, []string{`C:\x.exe`}, config.FileCheckConfig{})[0]; r.State != "unavailable" {
		t.Fatalf("a check out of time is unavailable, never not_found: %s", r.State)
	}
}

// Off Windows the guard refuses every non-drive path, so the file states are
// exercised through checkOneFile directly (Windows: TestNativeFileCheck).
func TestCheckOneFileStates(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "x.exe")
	if err := os.WriteFile(p, []byte("harmless"), 0o600); err != nil {
		t.Fatal(err)
	}
	budget := int64(fileCheckBudget)
	var r FileCheckResult
	checkOneFile(p, &r, &budget)
	if r.State != "found" || r.SHA256 == "" || r.Size != 8 || r.Modified == "" {
		t.Fatalf("found = %+v", r)
	}
	r = FileCheckResult{}
	checkOneFile(filepath.Join(dir, "gone.exe"), &r, &budget)
	if r.State != "not_found" {
		t.Fatalf("gone = %+v", r)
	}
	r = FileCheckResult{}
	checkOneFile(filepath.Join(dir, "nofolder", "x.exe"), &r, &budget)
	if r.State != "not_found" {
		t.Fatalf("missing folder = %+v", r)
	}
	r = FileCheckResult{}
	checkOneFile(dir, &r, &budget)
	if r.State != "unavailable" {
		t.Fatalf("a folder = %+v", r)
	}
	if runtime.GOOS != "windows" {
		if err := os.Symlink(p, filepath.Join(dir, "link.exe")); err == nil {
			r = FileCheckResult{}
			checkOneFile(filepath.Join(dir, "link.exe"), &r, &budget)
			if r.State == "found" || r.SHA256 != "" {
				t.Fatalf("a link is never followed: %+v", r)
			}
		}
	}
}
