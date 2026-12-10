//go:build linux

package collectors

import (
	"context"
	"os/exec"
	"time"

	"zenplus-agent/internal/model"
)

// Linux reports no prerequisites (the Windows security event settings do not apply).
func hostPrerequisites(context.Context) []model.Prerequisite { return nil }

// hostTimeSource asks systemd (timedatectl); without it the time source is not reported.
func hostTimeSource(ctx context.Context) *model.TimeSource {
	if _, err := lookupExecPath("timedatectl"); err != nil {
		return nil
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	show, err := exec.CommandContext(cctx, "timedatectl", "show", "-p", "NTP", "-p", "NTPSynchronized").Output()
	if err != nil {
		return &model.TimeSource{Detail: "time synchronization status could not be read"}
	}
	// Only systemd-timesyncd answers show-timesync; chrony and ntpd leave the server unnamed.
	timesync, _ := exec.CommandContext(cctx, "timedatectl", "show-timesync", "-p", "ServerName", "-p", "ServerAddress").Output()
	return timedatectlTimeSource(string(show), string(timesync))
}
