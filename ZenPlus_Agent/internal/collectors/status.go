package collectors

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"sync"
	"time"

	"zenplus-agent/internal/model"
)

// ErrChannelNotFound is an event channel that does not exist on this host
// (a role or product not installed, a typo in the policy). It is reported as
// a collection error, never as zero events.
var ErrChannelNotFound = errors.New("event channel not found on this server")

func channelNotFound(channel string) error {
	return fmt.Errorf("%s: %w", channel, ErrChannelNotFound)
}

// statusMaxError bounds an error text in the status block.
const statusMaxError = 300

// collectorStatus keeps, per collector, what it last did since the agent started.
var collectorStatus = struct {
	sync.Mutex
	by      map[string]model.CollectorStatus
	missing map[string]bool
}{by: map[string]model.CollectorStatus{}, missing: map[string]bool{}}

// recordRun notes one run of a collector: its duration and the errors it added.
func recordRun(name string, started time.Time, took time.Duration, errs []string) {
	collectorStatus.Lock()
	defer collectorStatus.Unlock()
	st := collectorStatus.by[name]
	at := started.UTC()
	st.LastRun = &at
	st.DurationMS = took.Milliseconds()
	st.Runs++
	if len(errs) == 0 {
		st.LastSuccess = &at
		st.LastError = ""
		st.ErrorSince = nil
	} else {
		st.Failures++
		st.LastError = truncateUTF8(errs[0], statusMaxError)
		if st.ErrorSince == nil {
			st.ErrorSince = &at
		}
	}
	collectorStatus.by[name] = st
}

// setMissingChannels replaces the channels the last event run could not find.
func setMissingChannels(channels []string) {
	collectorStatus.Lock()
	defer collectorStatus.Unlock()
	collectorStatus.missing = map[string]bool{}
	for _, c := range channels {
		collectorStatus.missing[c] = true
	}
}

// CollectorStatuses returns a copy of every collector's status.
func CollectorStatuses() map[string]model.CollectorStatus {
	collectorStatus.Lock()
	defer collectorStatus.Unlock()
	out := make(map[string]model.CollectorStatus, len(collectorStatus.by))
	for k, v := range collectorStatus.by {
		out[k] = v
	}
	return out
}

// MissingChannels lists, sorted, the event channels the last event run could not find.
func MissingChannels() []string {
	collectorStatus.Lock()
	defer collectorStatus.Unlock()
	out := make([]string, 0, len(collectorStatus.missing))
	for c := range collectorStatus.missing {
		out = append(out, c)
	}
	sort.Strings(out)
	return out
}

// ResetStatus clears the status block (tests).
func ResetStatus() {
	collectorStatus.Lock()
	collectorStatus.by = map[string]model.CollectorStatus{}
	collectorStatus.missing = map[string]bool{}
	collectorStatus.Unlock()
	hostChecks.Lock()
	hostChecks.at = time.Time{}
	hostChecks.running = false
	hostChecks.prereqs = nil
	hostChecks.timeSource = nil
	hostChecks.Unlock()
}

// newErrors lists, sorted by key, the errors added or changed since before.
func newErrors(before, after map[string]string) []string {
	keys := []string{}
	for k, v := range after {
		if old, ok := before[k]; !ok || old != v {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+": "+after[k])
	}
	return out
}

// HostCheckInterval is how often prerequisites and the time source are read.
const HostCheckInterval = 15 * time.Minute

var hostChecks = struct {
	sync.Mutex
	at         time.Time
	running    bool
	prereqs    []model.Prerequisite
	timeSource *model.TimeSource
}{}

// Seams for tests; production reads the host.
var (
	checkPrerequisites = hostPrerequisites
	checkTimeSource    = hostTimeSource
)

// RefreshHostChecks reads the prerequisites and the time source now. Both
// only read; the agent never changes host settings.
func RefreshHostChecks(ctx context.Context, now time.Time) {
	refreshHostChecks(ctx, now, checkPrerequisites, checkTimeSource)
}

func refreshHostChecks(ctx context.Context, now time.Time, readPrereqs func(context.Context) []model.Prerequisite,
	readTime func(context.Context) *model.TimeSource) {
	cctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	prereqs := readPrereqs(cctx)
	ts := readTime(cctx)
	cancel()
	hostChecks.Lock()
	hostChecks.prereqs, hostChecks.timeSource, hostChecks.at = prereqs, ts, now.UTC()
	hostChecks.running = false
	hostChecks.Unlock()
}

// hostChecksRunning reports whether a background refresh is in flight (tests).
func hostChecksRunning() bool {
	hostChecks.Lock()
	defer hostChecks.Unlock()
	return hostChecks.running
}

// HostChecks returns the last prerequisites and time source and starts a
// refresh in the background when they are older than HostCheckInterval, so a
// slow host command never delays a heartbeat. The time is nil until the
// first check has finished.
func HostChecks(ctx context.Context, now time.Time) ([]model.Prerequisite, *model.TimeSource, *time.Time) {
	hostChecks.Lock()
	defer hostChecks.Unlock()
	if !hostChecks.running && (hostChecks.at.IsZero() || now.Sub(hostChecks.at) >= HostCheckInterval) {
		hostChecks.running = true
		go refreshHostChecks(context.WithoutCancel(ctx), now, checkPrerequisites, checkTimeSource)
	}
	if hostChecks.at.IsZero() {
		return nil, nil, nil
	}
	at := hostChecks.at
	prereqs := append([]model.Prerequisite{}, hostChecks.prereqs...)
	var ts *model.TimeSource
	if hostChecks.timeSource != nil {
		copied := *hostChecks.timeSource
		ts = &copied
	}
	return prereqs, ts, &at
}
