//go:build linux

package selfupdate

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const installDir = "/opt/zenplus-agent"
const installed = installDir + "/zenplus-agent"
const stage = installDir + "/.upgrade"
const marker = stage + "/healthy"
const unit = "zenplus-agent.service"

// Only the fixed, root-owned systemd installation can update itself.
func ManagedLinux() bool {
	exe, err := os.Executable()
	if err != nil || exe != installed || os.Geteuid() != 0 {
		return false
	}
	for _, path := range []string{"/opt", installDir, installed} {
		st, err := os.Lstat(path)
		if err != nil || st.Mode()&os.ModeSymlink != 0 || st.Mode().Perm()&0022 != 0 || st.Sys().(*syscall.Stat_t).Uid != 0 {
			return false
		}
	}
	_, err = os.Stat("/run/systemd/system")
	return err == nil
}

// Never unpack archive paths. Write only the expected regular executable.
func extractBinary(src io.Reader, dst io.Writer) error {
	gz, err := gzip.NewReader(src)
	if err != nil {
		return err
	}
	defer gz.Close()
	tr := tar.NewReader(io.LimitReader(gz, 100<<20))
	found := false
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if hdr.Typeflag != tar.TypeReg {
			return fmt.Errorf("unexpected archive entry type")
		}
		if hdr.Name == "README.txt" && hdr.Size <= 64<<10 {
			continue
		}
		if found || hdr.Name != "zenplus-agent" || hdr.Size <= 0 || hdr.Size > 96<<20 {
			return fmt.Errorf("unexpected agent archive entry")
		}
		if _, err := io.CopyN(dst, tr, hdr.Size); err != nil {
			return err
		}
		found = true
	}
	if !found {
		return fmt.Errorf("missing agent executable")
	}
	return nil
}

func run(timeout time.Duration, cmd string, args ...string) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	data, err := exec.CommandContext(ctx, cmd, args...).Output()
	return strings.TrimSpace(string(data)), err
}

func launchInstaller(pkgPath, _, _ string) error {
	defer os.RemoveAll(filepath.Dir(pkgPath))
	if !ManagedLinux() {
		return fmt.Errorf("upgrade requires the standard root-owned systemd installation")
	}
	v := strings.TrimSuffix(strings.TrimPrefix(filepath.Base(pkgPath), "zenplus-agent-"), ".tar.gz")
	if !linuxVersion.MatchString(v) {
		return fmt.Errorf("invalid version")
	}
	// One root-only directory on the installation filesystem is both a lock
	// and the staging area. Never reuse a directory from a previous attempt.
	if err := os.Mkdir(stage, 0700); err != nil {
		return err
	}
	handedOff := false
	defer func() {
		if !handedOff {
			_ = os.RemoveAll(stage)
		}
	}()
	f, err := os.Open(pkgPath)
	if err != nil {
		return err
	}
	defer f.Close()
	next := stage + "/next"
	out, err := os.OpenFile(next, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0755)
	if err != nil {
		return err
	}
	err = extractBinary(f, out)
	if err == nil {
		err = out.Sync()
	}
	closeErr := out.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	version, err := run(15*time.Second, next, "version")
	if err != nil || version != v {
		return fmt.Errorf("staged binary failed version check")
	}
	pid, err := run(10*time.Second, "/usr/bin/systemctl", "show", "--property=MainPID", "--value", unit)
	if err != nil || pid != fmt.Sprint(os.Getpid()) {
		return fmt.Errorf("not the active systemd agent")
	}
	// systemd starts a separate unit so stopping the agent cannot kill the
	// upgrade supervisor. Neither credentials nor URLs enter the command line.
	_, err = run(15*time.Second, "/usr/bin/systemd-run", "--collect", "--unit=zenplus-agent-upgrade", "--property=Type=exec", installed, "finish-linux-update", v)
	handedOff = err == nil
	return err
}

// Called only after a successful authenticated heartbeat. Bind confirmation
// to both the running version and systemd's new MainPID.
func ConfirmHeartbeat(version string) {
	if _, err := os.Stat(stage); err == nil && ManagedLinux() {
		_ = os.WriteFile(marker, []byte(fmt.Sprintf("%s %d", version, os.Getpid())), 0600)
	}
}

func restart() error {
	_, err := run(45*time.Second, "/usr/bin/systemctl", "restart", unit)
	return err
}

func waitHealthy(version string) bool {
	deadline := time.Now().Add(150 * time.Second)
	for time.Now().Before(deadline) {
		time.Sleep(2 * time.Second)
		data, err := os.ReadFile(marker)
		if err != nil {
			continue
		}
		pid, err := run(5*time.Second, "/usr/bin/systemctl", "show", "--property=MainPID", "--value", unit)
		if err == nil && string(data) == version+" "+pid {
			return true
		}
	}
	return false
}

// FinishLinuxUpdate runs in the separate transient unit. Keep the exact old
// inode and restore the attempt record if the replacement cannot check in.
func FinishLinuxUpdate(args []string, current string) error {
	if len(args) != 1 || !linuxVersion.MatchString(args[0]) || !IsNewer(args[0], current) || !ManagedLinux() {
		return fmt.Errorf("invalid Linux upgrade handoff")
	}
	info, err := os.Lstat(stage)
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0700 || info.Sys().(*syscall.Stat_t).Uid != 0 {
		return fmt.Errorf("invalid staging directory")
	}
	time.Sleep(2 * time.Second) // allow the command acknowledgement to leave
	const attempt = "/var/lib/zenplus-agent/state/update-attempt.json"
	record, _ := os.ReadFile(attempt)
	keep := false
	defer func() {
		if !keep {
			_ = os.RemoveAll(stage)
		}
	}()
	if err := os.Link(installed, stage+"/previous"); err != nil {
		return err
	}
	if err := os.Rename(stage+"/next", installed); err != nil {
		return err
	}
	if restart() == nil && waitHealthy(args[0]) {
		return nil
	}
	if err := os.Rename(stage+"/previous", installed); err != nil {
		keep = true
		return fmt.Errorf("restore previous agent: %w", err)
	}
	if len(record) > 0 {
		_ = os.WriteFile(attempt, record, 0600)
	}
	_, _ = run(10*time.Second, "/usr/bin/systemctl", "reset-failed", unit)
	if err := restart(); err != nil {
		return fmt.Errorf("restart restored agent: %w", err)
	}
	return fmt.Errorf("health check failed, previous agent restored")
}
