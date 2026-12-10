package collectors

import (
	"context"
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

func TestRecordRunKeepsSuccessAndErrorSince(t *testing.T) {
	ResetStatus()
	t0 := time.Date(2026, 12, 10, 8, 0, 0, 0, time.UTC)
	recordRun("cpu", t0, 15*time.Millisecond, nil)
	recordRun("cpu", t0.Add(time.Minute), 20*time.Millisecond, []string{"cpu: boom"})
	recordRun("cpu", t0.Add(2*time.Minute), 30*time.Millisecond, []string{"cpu: still"})
	st := CollectorStatuses()["cpu"]
	if st.Runs != 3 || st.Failures != 2 || st.DurationMS != 30 || st.LastError != "cpu: still" {
		t.Fatalf("%+v", st)
	}
	if !st.LastSuccess.Equal(t0) || !st.ErrorSince.Equal(t0.Add(time.Minute)) || !st.LastRun.Equal(t0.Add(2*time.Minute)) {
		t.Fatalf("times %+v", st)
	}
	recordRun("cpu", t0.Add(3*time.Minute), time.Millisecond, nil)
	st = CollectorStatuses()["cpu"]
	if st.LastError != "" || st.ErrorSince != nil || !st.LastSuccess.Equal(t0.Add(3*time.Minute)) {
		t.Fatalf("a clean run clears the error: %+v", st)
	}
	recordRun("event_log", t0, 0, []string{strings.Repeat("é", 400)})
	if got := CollectorStatuses()["event_log"].LastError; len(got) > statusMaxError {
		t.Fatalf("error not bounded: %d bytes", len(got))
	}
}

func TestNewErrorsListsOnlyAddedOrChanged(t *testing.T) {
	got := newErrors(map[string]string{"a": "1", "b": "2"}, map[string]string{"a": "1", "b": "3", "c": "4"})
	if strings.Join(got, "|") != "b: 3|c: 4" {
		t.Fatal(got)
	}
}

func TestCollectRecordsEveryCollectorThatRan(t *testing.T) {
	ResetStatus()
	ResetSchedule()
	cfg := config.Config{}
	cfg.Collectors.Memory.Enabled = true
	CollectWithEventCursors(context.Background(), cfg, nil)
	st, ok := CollectorStatuses()["memory"]
	if !ok || st.Runs != 1 || st.LastRun == nil {
		t.Fatalf("memory run not recorded: %+v", CollectorStatuses())
	}
	if _, ok := CollectorStatuses()["cpu"]; ok {
		t.Fatal("a collector that is off has no status")
	}
}

// D8: in summary mode an absent channel is an error and no zero reading.
func TestSummaryModeMissingChannelIsAnError(t *testing.T) {
	ResetStatus()
	original := countEventLog
	defer func() { countEventLog = original }()
	countEventLog = func(q eventLogQuery) (int, []int, error) {
		if q.Channel == "Microsoft-Windows-Sysmon/Operational" {
			return 0, nil, channelNotFound(q.Channel)
		}
		return 3, []int{7036}, nil
	}
	filters := []config.EventLogFilter{
		{Channel: "System", Levels: []string{"error"}},
		{Channel: "Microsoft-Windows-Sysmon/Operational", Levels: []string{"information"}, IDs: []int{1}},
	}
	errs := map[string]string{}
	var metrics []map[string]any
	collectEventLog(context.Background(), config.EventLogConfig{Filters: &filters}, func(kind string, data map[string]any) {
		metrics = append(metrics, data)
	}, errs)
	if len(metrics) != 1 || metrics[0]["log_name"] != "System" {
		t.Fatalf("the missing channel must not read as zero events: %v", metrics)
	}
	msg := errs["event_log:Microsoft-Windows-Sysmon/Operational"]
	if !strings.Contains(msg, "not found") {
		t.Fatalf("missing channel not reported: %v", errs)
	}
	if got := MissingChannels(); len(got) != 1 || got[0] != "Microsoft-Windows-Sysmon/Operational" {
		t.Fatal(got)
	}
	countEventLog = func(q eventLogQuery) (int, []int, error) { return 0, nil, nil }
	collectEventLog(context.Background(), config.EventLogConfig{Filters: &filters}, func(string, map[string]any) {}, map[string]string{})
	if len(MissingChannels()) != 0 {
		t.Fatal("a channel that exists again is no longer missing")
	}
}

func TestDetailModeMissingChannelIsListed(t *testing.T) {
	ResetStatus()
	original := readDetailedEvents
	defer func() { readDetailedEvents = original }()
	readDetailedEvents = func(ctx context.Context, q detailQuery, cursor string, limit, messageBytes int) (detailRead, error) {
		return detailRead{}, channelNotFound(q.Channel)
	}
	filters := []config.EventLogFilter{{Channel: "Microsoft-Windows-PowerShell/Operational", Levels: []string{"verbose"}, IDs: []int{4104}}}
	r := Result{Inventory: map[string]any{}, Errors: map[string]string{}}
	collectEventDetails(context.Background(), config.EventLogConfig{Filters: &filters}, nil, &r)
	if !errors.Is(channelNotFound("x"), ErrChannelNotFound) {
		t.Fatal("not wrapped")
	}
	// Every detail query failed with "not found" here, including the agent's own System query.
	if got := MissingChannels(); len(got) == 0 || got[0] != "Microsoft-Windows-PowerShell/Operational" {
		t.Fatal(got)
	}
}

func TestHostChecksRefreshInBackgroundAndCache(t *testing.T) {
	ResetStatus()
	var calls atomic.Int32
	origP, origT := checkPrerequisites, checkTimeSource
	defer func() {
		waitHostChecks(t)
		checkPrerequisites, checkTimeSource = origP, origT
	}()
	checkPrerequisites = func(context.Context) []model.Prerequisite {
		calls.Add(1)
		return []model.Prerequisite{{Key: PrereqSysmon, State: "missing"}}
	}
	checkTimeSource = func(context.Context) *model.TimeSource { return &model.TimeSource{Source: "dc01"} }
	now := time.Date(2026, 12, 10, 8, 0, 0, 0, time.UTC)
	if p, ts, at := HostChecks(context.Background(), now); p != nil || ts != nil || at != nil {
		t.Fatal("nothing is reported before the first check finished")
	}
	waitHostChecks(t)
	RefreshHostChecks(context.Background(), now) // what the background run does
	p, ts, at := HostChecks(context.Background(), now.Add(time.Minute))
	if len(p) != 1 || ts == nil || ts.Source != "dc01" || at == nil || !at.Equal(now) {
		t.Fatal(p, ts, at)
	}
	if n := calls.Load(); n < 1 || n > 2 {
		t.Fatalf("checks ran %d times", n)
	}
}

func waitHostChecks(t *testing.T) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); hostChecksRunning(); {
		if time.Now().After(deadline) {
			t.Fatal("background host check did not finish")
		}
		time.Sleep(5 * time.Millisecond)
	}
}
