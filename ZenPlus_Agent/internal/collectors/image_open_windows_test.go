//go:build windows

package collectors

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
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
