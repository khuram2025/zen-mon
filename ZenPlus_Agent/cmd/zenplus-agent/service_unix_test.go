//go:build !windows

package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"zenplus-agent/internal/config"
)

const testPEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"

func TestPrepareLinuxConfigNewInstallNeedsController(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent.yaml")
	if _, err := prepareLinuxConfig(path, installOptions{}); err == nil ||
		!strings.Contains(err.Error(), "--controller-url") {
		t.Fatalf("want --controller-url error, got %v", err)
	}
}

func TestPrepareLinuxConfigNewInstallDefaults(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent.yaml")
	cfg, err := prepareLinuxConfig(path, installOptions{ControllerURL: "https://zenplus.example.com/"})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.ControllerURL != "https://zenplus.example.com" {
		t.Fatalf("controller = %q", cfg.ControllerURL)
	}
	if cfg.DataDir != linuxDataDir {
		t.Fatalf("data dir = %q", cfg.DataDir)
	}
	if !cfg.VerifyTLS {
		t.Fatal("TLS verification must stay on")
	}
	if cfg.Collectors.EventLog.Enabled || len(cfg.Collectors.Services.Watchlist) != 0 {
		t.Fatal("Windows-only collectors must be off for Linux")
	}
	if cfg.APM.Enabled {
		t.Fatal("APM must stay off")
	}
}

func TestPrepareLinuxConfigUpgradeKeepsExistingSettings(t *testing.T) {
	path := filepath.Join(t.TempDir(), "agent.yaml")
	cfg := config.Default()
	cfg.ControllerURL = "https://old.example.com"
	cfg.DataDir = "/srv/zenplus"
	cfg.Labels = map[string]string{"role": "db"}
	if err := config.Save(path, cfg); err != nil {
		t.Fatal(err)
	}

	// Re-running the installer without an address keeps the configured one.
	got, err := prepareLinuxConfig(path, installOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if got.ControllerURL != "https://old.example.com" || got.DataDir != "/srv/zenplus" || got.Labels["role"] != "db" {
		t.Fatalf("existing settings changed: %+v", got)
	}

	got, err = prepareLinuxConfig(path, installOptions{ControllerURL: "https://new.example.com"})
	if err != nil {
		t.Fatal(err)
	}
	if got.ControllerURL != "https://new.example.com" || got.DataDir != "/srv/zenplus" {
		t.Fatalf("controller not moved or data dir lost: %+v", got)
	}
}

func TestPrepareLinuxConfigCopiesControllerCA(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "etc", "agent.yaml")
	src := filepath.Join(dir, "handed-over.pem")
	if err := os.WriteFile(src, []byte(testPEM), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := prepareLinuxConfig(path, installOptions{
		ControllerURL:    "https://zenplus.example.com",
		ControllerCAFile: src,
	})
	if err != nil {
		t.Fatal(err)
	}
	want := filepath.Join(dir, "etc", linuxCAFileName)
	if cfg.Security.ControllerCAFile != want {
		t.Fatalf("CA file = %q, want %q", cfg.Security.ControllerCAFile, want)
	}
	b, err := os.ReadFile(want)
	if err != nil || string(b) != testPEM {
		t.Fatalf("CA not copied: %v %q", err, b)
	}
}

func TestPrepareLinuxConfigRejectsNonPEMCA(t *testing.T) {
	dir := t.TempDir()
	src := filepath.Join(dir, "ca.der")
	if err := os.WriteFile(src, []byte{0x30, 0x82}, 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := prepareLinuxConfig(filepath.Join(dir, "agent.yaml"), installOptions{
		ControllerURL:    "https://zenplus.example.com",
		ControllerCAFile: src,
	})
	if err == nil || !strings.Contains(err.Error(), "no PEM certificate") {
		t.Fatalf("want PEM error, got %v", err)
	}
}

func TestLinuxUnitRunsServiceWithConfig(t *testing.T) {
	unit := linuxUnit("/opt/zenplus-agent/zenplus-agent", "/etc/zenplus-agent/agent.yaml")
	if !strings.Contains(unit, "ExecStart=/opt/zenplus-agent/zenplus-agent service --config /etc/zenplus-agent/agent.yaml") {
		t.Fatalf("unit does not run the service command:\n%s", unit)
	}
}

// installService end to end on a fresh host and on a re-run (upgrade), with
// the unit path, systemctl and the root check pointed at the test.
func TestInstallServiceFreshHostThenUpgrade(t *testing.T) {
	root := t.TempDir()
	var calls [][]string
	restore := []func(){}
	oldUnit, oldCtl, oldRoot, oldData := linuxUnitPath, systemctl, isRoot, linuxDataDir
	restore = append(restore, func() { linuxUnitPath, systemctl, isRoot, linuxDataDir = oldUnit, oldCtl, oldRoot, oldData })
	defer func() {
		for _, f := range restore {
			f()
		}
	}()
	linuxUnitPath = filepath.Join(root, "zenplus-agent.service")
	linuxDataDir = filepath.Join(root, "var", "lib", "zenplus-agent")
	systemctl = func(args ...string) error { calls = append(calls, args); return nil }
	isRoot = func() bool { return true }

	// /etc/zenplus-agent does not exist yet on a fresh host.
	configPath := filepath.Join(root, "etc", "zenplus-agent", "agent.yaml")
	exe := filepath.Join(root, "opt", "zenplus-agent")
	if err := installService(exe, configPath, installOptions{ControllerURL: "https://zenplus.example.com"}); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(configPath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("config mode = %v", info.Mode().Perm())
	}
	if st, err := os.Stat(linuxDataDir); err != nil || st.Mode().Perm() != 0o700 {
		t.Fatalf("data dir: %v %v", err, st)
	}
	unit, err := os.ReadFile(linuxUnitPath)
	if err != nil || !strings.Contains(string(unit), exe+" service --config "+configPath) {
		t.Fatalf("unit: %v\n%s", err, unit)
	}
	want := [][]string{{"daemon-reload"}, {"enable", "zenplus-agent.service"}, {"restart", "zenplus-agent.service"}}
	if fmt.Sprint(calls) != fmt.Sprint(want) {
		t.Fatalf("systemctl calls = %v", calls)
	}
	cfg, err := config.LoadForEdit(configPath)
	if err != nil || cfg.ControllerURL != "https://zenplus.example.com" || cfg.DataDir != linuxDataDir {
		t.Fatalf("saved config: %v %+v", err, cfg)
	}

	// Re-run without flags: the upgrade keeps the configuration.
	calls = nil
	if err := installService(exe, configPath, installOptions{}); err != nil {
		t.Fatal(err)
	}
	cfg, _ = config.LoadForEdit(configPath)
	if cfg.ControllerURL != "https://zenplus.example.com" || len(calls) != 3 {
		t.Fatalf("upgrade changed config or skipped restart: %+v %v", cfg, calls)
	}
}

func TestInstallServiceRequiresRoot(t *testing.T) {
	old := isRoot
	defer func() { isRoot = old }()
	isRoot = func() bool { return false }
	if err := installService("/x", filepath.Join(t.TempDir(), "a.yaml"), installOptions{}); err == nil ||
		!strings.Contains(err.Error(), "root") {
		t.Fatalf("want root error, got %v", err)
	}
}
