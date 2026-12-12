//go:build windows

package collectors

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
	"zenplus-agent/internal/config"
)

func TestNativeImageSignatureOffline(t *testing.T) {
	system := filepath.Join(os.Getenv("SystemRoot"), "System32", "cmd.exe")
	f, refused := openExecImage(system)
	if refused != "" {
		t.Fatalf("open %s: %s", system, refused)
	}
	defer f.Close()
	// cmd.exe is catalog-signed on current Windows; embedded is accepted too.
	if sig := execSignature(f); sig != "signed_catalog" && sig != "signed" {
		t.Fatalf("cmd.exe signature = %q", sig)
	}
	plain := filepath.Join(t.TempDir(), "plain.exe")
	if err := os.WriteFile(plain, []byte("MZ not really a program"), 0o600); err != nil {
		t.Fatal(err)
	}
	budget := int64(execHashBudget)
	sum, st, sig := execImageFacts(plain, true, true, &budget)
	if st != "ok" || sum == "" || sig != "unsigned" {
		t.Fatalf("plain = %q %q %q", sum, st, sig)
	}
}

func TestNativeImageGuardRefusesJunctionsAndRemote(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "real")
	if err := os.Mkdir(target, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "x.exe"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	junction := filepath.Join(dir, "via")
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", junction, target).CombinedOutput(); err != nil {
		t.Skipf("mklink /J unavailable: %v %s", err, out)
	}
	budget := int64(execHashBudget)
	if sum, st, _ := execImageFacts(filepath.Join(junction, "x.exe"), true, true, &budget); sum != "" || st != imageNotLocal {
		t.Fatalf("through a junction = %q %q", sum, st)
	}
	if _, st, _ := execImageFacts(filepath.Join(target, "x.exe"), true, true, &budget); st != "ok" {
		t.Fatalf("direct = %q", st)
	}
	if _, st, _ := execImageFacts(`\\localhost\C$\Windows\System32\cmd.exe`, true, true, &budget); st != imageNotLocal {
		t.Fatalf("UNC = %q", st)
	}
	if _, st, _ := execImageFacts(filepath.Join(target, "x.exe")+":ads", true, true, &budget); st != imageNotLocal {
		t.Fatalf("stream = %q", st)
	}
}

// A junction anywhere above the image is refused before the image is opened.
func TestNativeImageGuardRefusesAJunctionHigherUp(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "real")
	if err := os.MkdirAll(filepath.Join(target, "sub", "deeper"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "sub", "deeper", "x.exe"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	junction := filepath.Join(dir, "via")
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", junction, target).CombinedOutput(); err != nil {
		t.Skipf("mklink /J unavailable: %v %s", err, out)
	}
	if f, st := openExecImage(filepath.Join(junction, "sub", "deeper", "x.exe")); f != nil || st != imageNotLocal {
		if f != nil {
			f.Close()
		}
		t.Fatalf("through a junction two levels up = %q", st)
	}
}

// Equal size and modification time, different content: never the old hash.
func TestNativeImageHashCacheFollowsFileIdentity(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "tool.exe")
	stamp := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	write := func(path, body string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, stamp, stamp); err != nil {
			t.Fatal(err)
		}
	}
	hash := func() string {
		t.Helper()
		budget := int64(execHashBudget)
		sum, st, _ := execImageFacts(p, true, true, &budget)
		if st != "ok" {
			t.Fatalf("status %q", st)
		}
		return sum
	}
	write(p, "AAAAAAAA")
	a := hash()
	write(p+".new", "BBBBBBBB")
	if err := os.Rename(p+".new", p); err != nil {
		t.Fatal(err)
	}
	b := hash()
	time.Sleep(20 * time.Millisecond)
	write(p, "CCCCCCCC")
	c := hash()
	if a == b || b == c {
		t.Fatalf("stale hash after replacement: %s %s %s", a, b, c)
	}
}

// File check on a real volume: a file (owner, created, SHA-1/MD5 on request,
// catalog signature for cmd.exe), a zero-byte file, a directory, a missing
// path, and a junction (refused, never followed).
func TestNativeFileCheck(t *testing.T) {
	dir := t.TempDir()
	empty := filepath.Join(dir, "empty.txt")
	if err := os.WriteFile(empty, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	target := t.TempDir()
	junction := filepath.Join(dir, "j")
	haveJunction := exec.Command("cmd", "/c", "mklink", "/J", junction, target).Run() == nil
	if haveJunction {
		if err := os.WriteFile(filepath.Join(target, "x.txt"), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cmdExe := filepath.Join(os.Getenv("SystemRoot"), "System32", "cmd.exe")
	paths := []string{cmdExe, empty, dir, filepath.Join(dir, "gone.txt"), filepath.Join(junction, "x.txt")}
	got := CheckFiles(context.Background(), paths, FileCheckHashes{SHA1: true, MD5: true}, config.FileCheckConfig{})
	c := got[0]
	if c.State != FileFound || c.Kind != "file" || c.Owner == "" || c.Created == "" || len(c.SHA1) != 40 || len(c.MD5) != 32 ||
		(c.Signature != "signed" && c.Signature != "signed_catalog") {
		t.Fatalf("cmd.exe = %+v", c)
	}
	if e := got[1]; e.State != FileFound || e.Size == nil || *e.Size != 0 {
		t.Fatalf("zero-byte file = %+v", e)
	}
	if d := got[2]; d.State != FileFound || d.Kind != "directory" || d.Owner == "" || d.SHA256 != "" {
		t.Fatalf("directory = %+v", d)
	}
	if g := got[3]; g.State != FileNotFound {
		t.Fatalf("missing = %+v", g)
	}
	if haveJunction {
		if j := got[4]; j.State != FileCouldNotCheck {
			t.Fatalf("through a junction = %+v", j)
		}
	}
}

// A process start names the signer of an embedded signature (what trusted
// publishers in a process execution rule compare with), from the same guarded
// handle and from the cache for the same file; catalog-signed and unsigned
// files name none. ZENPLUS_TEST_SIGNED_EXE names an embedded-signed program
// (the installed agent, for example); without it only the empty cases run.
func TestExecImageDetailsNameTheEmbeddedSigner(t *testing.T) {
	budget := int64(execHashBudget)
	system := filepath.Join(os.Getenv("SystemRoot"), "System32", "cmd.exe")
	if _, _, sig, pub := execImageDetails(system, true, false, &budget); sig != "signed" && pub != "" {
		t.Fatalf("cmd.exe (%s) names a signer %q", sig, pub)
	}
	plain := filepath.Join(t.TempDir(), "plain.exe")
	if err := os.WriteFile(plain, []byte("MZ not really a program"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, _, pub := execImageDetails(plain, true, false, &budget); pub != "" {
		t.Fatalf("an unsigned file names a signer %q", pub)
	}
	signed := os.Getenv("ZENPLUS_TEST_SIGNED_EXE")
	if signed == "" {
		t.Skip("ZENPLUS_TEST_SIGNED_EXE not set")
	}
	_, st, sig, pub := execImageDetails(signed, true, true, &budget)
	if st != "ok" || sig != "signed" || pub == "" {
		t.Fatalf("%s: hash %s, signature %s, signer %q", signed, st, sig, pub)
	}
	if _, _, sig2, pub2 := execImageDetails(signed, true, true, &budget); sig2 != sig || pub2 != pub {
		t.Fatalf("cached %s/%q, first read %s/%q", sig2, pub2, sig, pub)
	}
}
