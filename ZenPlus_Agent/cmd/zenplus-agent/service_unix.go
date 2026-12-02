//go:build !windows

package main

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"zenplus-agent/internal/agent"
	"zenplus-agent/internal/config"
)

const (
	serviceName        = "zenplus-agent"
	serviceDisplayName = "ZenPlus Agent"
)

func runService(configPath string) error {
	return agent.Run(context.Background(), agent.Options{ConfigPath: configPath, Foreground: false})
}

// Linux installation layout. The install script on the appliance
// (/api/v1/agents/install.sh) places the binary; everything else is written
// here so a re-run upgrades in place and keeps the agent's identity.
const linuxCAFileName = "controller-ca.pem"

// Host touchpoints, replaced in tests.
var (
	linuxDataDir  = "/var/lib/zenplus-agent"
	linuxUnitPath = "/etc/systemd/system/" + serviceName + ".service"
	systemctl     = runSystemctl
	isRoot        = func() bool { return os.Geteuid() == 0 }
)

func installService(exePath string, configPath string, opts installOptions) error {
	if runtime.GOOS != "linux" {
		return fmt.Errorf("%s service installation is not supported on %s", serviceDisplayName, runtime.GOOS)
	}
	if !isRoot() {
		return fmt.Errorf("install-service must be run as root")
	}
	resolvedExe, err := filepath.Abs(exePath)
	if err != nil {
		return err
	}
	resolvedConfig, err := filepath.Abs(configPath)
	if err != nil {
		return err
	}
	cfg, err := prepareLinuxConfig(resolvedConfig, opts)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(cfg.DataDir, 0o700); err != nil {
		return err
	}
	// The atomic save writes its temporary file beside the configuration.
	if err := os.MkdirAll(filepath.Dir(resolvedConfig), 0o755); err != nil {
		return err
	}
	if err := config.SaveAtomic(resolvedConfig, cfg); err != nil {
		return err
	}
	if err := os.Chmod(resolvedConfig, 0o600); err != nil {
		return err
	}
	if err := os.WriteFile(linuxUnitPath, []byte(linuxUnit(resolvedExe, resolvedConfig)), 0o644); err != nil {
		return err
	}
	if err := systemctl("daemon-reload"); err != nil {
		return err
	}
	if err := systemctl("enable", serviceName+".service"); err != nil {
		return err
	}
	// restart, not start: a re-run after replacing the binary is the upgrade.
	if err := systemctl("restart", serviceName+".service"); err != nil {
		return err
	}
	fmt.Printf("%s installed and started (controller %s)\n", serviceDisplayName, cfg.ControllerURL)
	return nil
}

// prepareLinuxConfig returns the configuration to write for a Linux
// installation. An existing file is kept as written apart from the values
// passed in; a new one gets Linux defaults and must name the appliance.
func prepareLinuxConfig(path string, opts installOptions) (config.Config, error) {
	_, statErr := os.Stat(path)
	existing := statErr == nil
	if statErr != nil && !os.IsNotExist(statErr) {
		return config.Config{}, statErr
	}
	cfg, err := config.LoadForEdit(path)
	if err != nil {
		return config.Config{}, err
	}
	if !existing {
		// Never fall back to a compiled-in appliance address.
		cfg.ControllerURL = ""
		cfg.DataDir = linuxDataDir
		// systemd services are collected; the default watchlist names
		// Windows services, which would only report as not found here.
		cfg.Collectors.Services.Watchlist = nil
		cfg.Collectors.EventLog.Enabled = false
	}
	if url := strings.TrimSpace(opts.ControllerURL); url != "" {
		normalized, err := config.NormalizeControllerURL(url)
		if err != nil {
			return config.Config{}, err
		}
		cfg.ControllerURL = normalized
	}
	if cfg.ControllerURL == "" {
		return config.Config{}, fmt.Errorf("--controller-url is required for a new installation")
	}
	if ca := strings.TrimSpace(opts.ControllerCAFile); ca != "" {
		dest := filepath.Join(filepath.Dir(path), linuxCAFileName)
		if err := copyCAFile(ca, dest); err != nil {
			return config.Config{}, err
		}
		cfg.Security.ControllerCAFile = dest
		cfg.VerifyTLS = true
	}
	if err := cfg.Validate(); err != nil {
		return config.Config{}, err
	}
	return cfg, nil
}

// copyCAFile keeps the trusted CA beside the configuration, so a bundle
// handed over in a temporary location still works after it is removed.
func copyCAFile(src, dest string) error {
	b, err := os.ReadFile(src)
	if err != nil {
		return fmt.Errorf("read controller CA file: %w", err)
	}
	if !bytes.Contains(b, []byte("-----BEGIN CERTIFICATE-----")) {
		return fmt.Errorf("controller CA file %s holds no PEM certificate", src)
	}
	if filepath.Clean(src) == filepath.Clean(dest) {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return err
	}
	return os.WriteFile(dest, b, 0o644)
}

func linuxUnit(exe, configPath string) string {
	return fmt.Sprintf(`[Unit]
Description=%s
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=%s service --config %s
Restart=always
RestartSec=10
WorkingDirectory=%s
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
`, serviceDisplayName, exe, configPath, filepath.Dir(exe))
}

func uninstallService() error {
	if runtime.GOOS != "linux" {
		return fmt.Errorf("%s service removal is not supported on %s", serviceDisplayName, runtime.GOOS)
	}
	if os.Geteuid() != 0 {
		return fmt.Errorf("uninstall-service must be run as root")
	}
	_ = runSystemctl("disable", "--now", serviceName+".service")
	if err := os.Remove(linuxUnitPath); err != nil && !os.IsNotExist(err) {
		return err
	}
	return runSystemctl("daemon-reload")
}

func runSystemctl(args ...string) error {
	cmd := exec.Command("systemctl", args...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("systemctl %v failed: %w: %s", args, err, string(out))
	}
	return nil
}
