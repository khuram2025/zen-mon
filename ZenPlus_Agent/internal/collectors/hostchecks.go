package collectors

import (
	"encoding/csv"
	"strings"
	"time"

	"zenplus-agent/internal/model"
)

// Prerequisite keys reported by Windows agents. Each is read only.
const (
	PrereqProcessCreationAudit = "process_creation_audit"
	PrereqProcessCommandLine   = "process_command_line"
	PrereqSysmon               = "sysmon"
	PrereqScriptBlockLogging   = "powershell_script_block_logging"
)

const (
	prereqOK      = "ok"
	prereqMissing = "missing"
	prereqUnknown = "unknown"
)

func prerequisite(key, state, detail string) model.Prerequisite {
	return model.Prerequisite{Key: key, State: state, Detail: truncateUTF8(detail, 200)}
}

// auditpolInclusion reads the "Inclusion Setting" column of
// `auditpol /get /subcategory:{guid} /r`. Success auditing is ok, "No
// Auditing" missing, anything else (a localised Windows) unknown.
func auditpolInclusion(output string) (string, string) {
	rows, err := csv.NewReader(strings.NewReader(strings.TrimSpace(output))).ReadAll()
	if err != nil || len(rows) < 2 {
		return prereqUnknown, "audit policy output not understood"
	}
	col := -1
	for i, h := range rows[0] {
		if strings.EqualFold(strings.TrimSpace(h), "Inclusion Setting") {
			col = i
		}
	}
	if col < 0 || col >= len(rows[1]) {
		return prereqUnknown, "audit policy output not understood"
	}
	setting := strings.TrimSpace(rows[1][col])
	switch {
	case strings.Contains(strings.ToLower(setting), "success"):
		return prereqOK, setting
	case strings.EqualFold(setting, "No Auditing"):
		return prereqMissing, "Process Creation auditing is off"
	}
	return prereqUnknown, setting
}

// w32tmFields are what `w32tm /query /status` says, in English. A
// localised Windows leaves fields empty: they are reported as unknown.
type w32tmFields struct {
	Source   string
	Leap     string
	LastSync string
}

func parseW32tmStatus(output string) w32tmFields {
	var f w32tmFields
	for _, line := range strings.Split(output, "\n") {
		name, value, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		value = strings.TrimSpace(value)
		switch strings.TrimSpace(name) {
		case "Source":
			f.Source = value
		case "Leap Indicator":
			f.Leap = value
		case "Last Successful Sync Time":
			f.LastSync = value
		}
	}
	return f
}

// lastSyncLayouts are the date formats w32tm prints in common locales.
var lastSyncLayouts = []string{
	"1/2/2006 3:04:05 PM", "01/02/2006 3:04:05 PM", "1/2/2006 15:04:05", "2/1/2006 15:04:05",
	"02/01/2006 15:04:05", "2006-01-02 15:04:05", "2006/01/02 15:04:05", "02.01.2006 15:04:05",
}

// windowsTimeSource builds the time source from the W32Time settings and w32tm.
func windowsTimeSource(kind, ntpServer string, status w32tmFields, loc *time.Location) *model.TimeSource {
	ts := &model.TimeSource{Type: kind, Source: strings.TrimSpace(ntpServer)}
	if status.Source != "" {
		ts.Source = strings.TrimSpace(strings.TrimSuffix(status.Source, ","))
	}
	freeRunning := strings.Contains(status.Source, "Local CMOS Clock") || strings.Contains(status.Source, "Free-running System Clock")
	switch {
	case strings.EqualFold(kind, "NoSync"):
		f := false
		ts.Synchronized = &f
		ts.Detail = "time synchronization is turned off (W32Time Type NoSync)"
	case freeRunning:
		f := false
		ts.Synchronized = &f
		ts.Detail = "the clock is not synchronized from a time source"
	case strings.HasPrefix(status.Leap, "3"):
		f := false
		ts.Synchronized = &f
		ts.Detail = "W32Time reports the clock as not synchronized"
	case strings.HasPrefix(status.Leap, "0"):
		t := true
		ts.Synchronized = &t
	}
	for _, layout := range lastSyncLayouts {
		if at, err := time.ParseInLocation(layout, status.LastSync, loc); err == nil {
			at = at.UTC()
			ts.LastSync = &at
			break
		}
	}
	if status.Source == "" && ts.Detail == "" {
		ts.Detail = "synchronization status could not be read"
	}
	return ts
}

// timedatectlTimeSource reads `timedatectl show` (and show-timesync when
// systemd-timesyncd is the client): NTP on, synchronized, the server name.
func timedatectlTimeSource(show, timesync string) *model.TimeSource {
	props := map[string]string{}
	for _, text := range []string{show, timesync} {
		for _, line := range strings.Split(text, "\n") {
			if k, v, ok := strings.Cut(strings.TrimSpace(line), "="); ok {
				props[k] = v
			}
		}
	}
	ts := &model.TimeSource{Type: "ntp"}
	if props["NTP"] == "no" {
		ts.Type = "none"
		ts.Detail = "network time synchronization is turned off"
	}
	switch props["NTPSynchronized"] {
	case "yes":
		t := true
		ts.Synchronized = &t
	case "no":
		f := false
		ts.Synchronized = &f
		if ts.Detail == "" {
			ts.Detail = "the clock is not synchronized from a time source"
		}
	default:
		ts.Detail = "synchronization status could not be read"
	}
	ts.Source = firstNonEmptyString(props["ServerName"], props["ServerAddress"])
	return ts
}

func firstNonEmptyString(values ...string) string {
	for _, v := range values {
		if strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}
