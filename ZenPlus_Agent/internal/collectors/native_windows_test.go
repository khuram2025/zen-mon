//go:build windows

package collectors

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/shirou/gopsutil/v4/process"

	"zenplus-agent/internal/config"
)

// powerShellJSON is used only by these tests, to compare the native
// collectors with what the previous PowerShell implementation reported.
func powerShellJSON(t *testing.T, script string, out any) {
	t.Helper()
	body, err := exec.Command("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script).Output()
	if err != nil {
		t.Skipf("PowerShell comparison unavailable: %v", err)
	}
	if err := json.Unmarshal(body, out); err != nil {
		t.Fatalf("decode PowerShell output: %v\n%s", err, body)
	}
}

func TestListServicesMatchesWin32Service(t *testing.T) {
	services, err := listServices()
	if err != nil {
		t.Fatal(err)
	}
	var wmi []struct {
		Name      string
		State     string
		StartMode string
	}
	powerShellJSON(t, `@(Get-CimInstance Win32_Service | Select-Object Name,State,StartMode) | ConvertTo-Json -Compress`, &wmi)

	native := make(map[string]serviceInfo, len(services))
	for _, svc := range services {
		native[strings.ToLower(svc.ServiceName)] = svc
	}
	missing, stateDiff, modeDiff, knownModes := 0, 0, 0, 0
	for _, w := range wmi {
		svc, ok := native[strings.ToLower(w.Name)]
		if !ok {
			missing++
			continue
		}
		if normalizeState(svc.State) != normalizeState(w.State) {
			stateDiff++ // a service may legitimately change state between the two reads
		}
		// WMI may hide start modes from an unprivileged caller. Compare
		// every available mode and keep the state checks above for all rows.
		if w.StartMode == "" || strings.EqualFold(w.StartMode, "Unknown") {
			continue
		}
		knownModes++
		if normalizeStartMode(svc.StartMode) != normalizeStartMode(w.StartMode) {
			modeDiff++
		}
	}
	if knownModes < 20 || missing > 2 || stateDiff > 3 || modeDiff > 2 {
		t.Fatalf("native services disagree with Win32_Service: wmi=%d native=%d missing=%d state=%d start_mode=%d known_modes=%d",
			len(wmi), len(services), missing, stateDiff, modeDiff, knownModes)
	}
	eventLog, ok := native["eventlog"]
	if !ok || normalizeState(eventLog.State) != "running" || eventLog.PID <= 0 || eventLog.Description == "" {
		t.Fatalf("EventLog service not reported correctly: %+v", eventLog)
	}
}

func TestReadSystemCounters(t *testing.T) {
	counters, err := readSystemCounters()
	if err != nil {
		t.Fatal(err)
	}
	if counters["committed_bytes"] <= 0 || counters["cached_bytes"] <= 0 {
		t.Fatalf("memory counters missing: %v", counters)
	}
	if queue, ok := counters["load_1"]; !ok || queue < 0 {
		t.Fatalf("processor queue length missing: %v", counters)
	}
}

func TestCountEventsMatchesGetWinEvent(t *testing.T) {
	filters := []config.EventLogFilter{{Channel: "System", Levels: []string{"Information"}}}
	cfg := config.Default().Collectors.EventLog
	cfg.Filters = &filters
	// A circular System log can evict its oldest records while the second
	// reader runs. Stay within recent history on busy hosts.
	cfg.LookbackMinutes = 30
	queries, err := eventLogQueries(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// Both readers must see the same interval, even on a busy Windows host.
	// Relative lookbacks advance during the native scan and PowerShell startup.
	end := time.Now().UTC().Add(-time.Minute).Truncate(time.Second)
	start := end.Add(-time.Duration(cfg.LookbackMinutes) * time.Minute).Format(time.RFC3339)
	stop := end.Format(time.RFC3339)
	q := queries[0]
	q.XPaths[0] = strings.Replace(q.XPaths[0], "timediff(@SystemTime) <= 1800000",
		"@SystemTime >= '"+start+"' and @SystemTime <= '"+stop+"'", 1)
	if !strings.Contains(q.XPaths[0], start) {
		t.Fatal("expected a 30-minute event filter")
	}
	count, sample, err := countEvents(q)
	if err != nil {
		t.Fatal(err)
	}
	var psCount int
	powerShellJSON(t, `@(Get-WinEvent -FilterHashtable @{LogName='System';Level=4;StartTime=[datetime]'`+start+`';EndTime=[datetime]'`+stop+`'} -ErrorAction SilentlyContinue).Count | ConvertTo-Json`, &psCount)
	if count != psCount {
		t.Fatalf("native count %d, Get-WinEvent count %d", count, psCount)
	}
	if count > 0 && (len(sample) == 0 || len(sample) > eventLogSampleIDs) {
		t.Fatalf("sample IDs = %v for %d events", sample, count)
	}
}

// D8 (agent 1.15.0): a channel that does not exist is an error, never a zero
// reading that looks like a quiet channel.
func TestCountEventsReportsMissingChannel(t *testing.T) {
	count, sample, err := countEvents(eventLogQuery{
		Channel: "ZenPlus-Does-Not-Exist/Operational", Level: "error",
		XPaths: []string{"*[System[Level=2]]"},
	})
	if !errors.Is(err, ErrChannelNotFound) || count != 0 || len(sample) != 0 {
		t.Fatalf("missing channel = %d %v %v, want ErrChannelNotFound and no events", count, sample, err)
	}
}

func TestInstalledSoftwareReadsUninstallEntries(t *testing.T) {
	items, err := installedSoftware()
	if err != nil {
		t.Fatal(err)
	}
	if len(items) == 0 {
		t.Skip("no installed software registered on this host")
	}
	for _, item := range items {
		if item["package_name"] == "" || item["architecture"] == "" || item["source"] == "" {
			t.Fatalf("incomplete software entry: %v", item)
		}
	}
}

func TestCPUCollectionNeedsNoSamplingSleepAfterTheFirst(t *testing.T) {
	cpuState.Lock()
	cpuState.taken = false
	cpuState.Unlock()
	run := func() (map[string]any, time.Duration) {
		var data map[string]any
		errs := map[string]string{}
		start := time.Now()
		collectCPU(context.Background(), func(_ string, d map[string]any) { data = d }, errs)
		if len(errs) > 0 {
			t.Fatalf("cpu errors: %v", errs)
		}
		return data, time.Since(start)
	}
	run()
	time.Sleep(200 * time.Millisecond)
	data, elapsed := run()
	if elapsed > 150*time.Millisecond {
		t.Fatalf("second CPU collection took %s; it should not sample-sleep", elapsed)
	}
	for _, key := range []string{"cpu_total_pct", "cpu_idle_pct", "cpu_user_pct", "cpu_system_pct", "cpu_iowait_pct", "per_core"} {
		if _, ok := data[key]; !ok {
			t.Fatalf("cpu sample missing %q: %v", key, data)
		}
	}
	if total := data["cpu_total_pct"].(float64); total < 0 || total > 100 {
		t.Fatalf("cpu_total_pct = %v", total)
	}
}

func TestProcessSnapshotMatchesPerProcessQueries(t *testing.T) {
	snapshot, err := processSnapshot(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	pids, err := process.Pids()
	if err != nil {
		t.Fatal(err)
	}
	// Processes come and go between the two reads, and PID 0 is omitted.
	if diff := len(snapshot) - len(pids); diff < -10 || diff > 10 {
		t.Fatalf("snapshot has %d processes, the system reports %d", len(snapshot), len(pids))
	}
	self := int32(os.Getpid())
	var entry *processSnapshotEntry
	for i := range snapshot {
		if snapshot[i].PID == self {
			entry = &snapshot[i]
		}
		if snapshot[i].PID == 0 {
			t.Fatal("snapshot includes the idle process")
		}
	}
	if entry == nil {
		t.Fatal("snapshot is missing the test process")
	}
	p, err := process.NewProcess(self)
	if err != nil {
		t.Fatal(err)
	}
	name, _ := p.Name()
	created, _ := p.CreateTime()
	if !strings.EqualFold(entry.Name, name) || entry.CreatedMs != created {
		t.Fatalf("snapshot %+v disagrees with gopsutil name=%q created=%d", *entry, name, created)
	}
	if entry.Threads <= 0 || entry.Handles <= 0 || entry.RSS == 0 {
		t.Fatalf("snapshot counters missing: %+v", *entry)
	}
}
