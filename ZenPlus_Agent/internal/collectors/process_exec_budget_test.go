package collectors

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"
	"testing"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

// Regression for the batch boundary found by Codex at 8eb707e: at the policy
// maximum, 1767 long-path records became a 2,098,707-byte batch (limit
// 2,097,152), which was refused and retried unchanged. Long image paths,
// every record accepted by the reader.
func fakeLongExecReader(t *testing.T) {
	t.Helper()
	orig := readDetailedEvents
	t.Cleanup(func() { readDetailedEvents = orig })
	id := regexp.MustCompile("<EventRecordID>[0-9]+</EventRecordID>")
	raw := strings.ReplaceAll(xml4688, `C:\Windows\System32\cmd.exe`, `C:\`+strings.Repeat(`TestDirectory\`, 36)+"lab.exe")
	readDetailedEvents = func(_ context.Context, q detailQuery, cursor string, limit, _ int) (detailRead, error) {
		events := make([]detailEvent, 0, limit)
		for i := 1; i <= limit; i++ {
			events = append(events, detailEvent{Raw: id.ReplaceAllString(raw, fmt.Sprintf("<EventRecordID>%d</EventRecordID>", i)), Bookmark: fmt.Sprintf("b%d", i)})
		}
		return detailRead{Events: events, More: true}, nil
	}
}

func marshalExecBatch(t *testing.T, r Result) int {
	t.Helper()
	batch := model.Batch{BatchID: strings.Repeat("a", 36), AgentID: strings.Repeat("b", 36), ServerID: strings.Repeat("c", 36),
		ConfigHash: strings.Repeat("d", 64), AgentVersion: model.AgentVersion, SequenceStart: 1 << 62, SequenceEnd: 1<<62 + 5000,
		Metrics: r.Metrics, Inventory: r.Inventory, Events: []model.EventSummary{},
		Health: model.Health{Status: "degraded", CollectorErrors: map[string]string{"process_exec:sysmon_1": strings.Repeat("e", 256)}}}
	data, err := json.Marshal(batch)
	if err != nil {
		t.Fatal(err)
	}
	return len(data)
}

func TestExecBatchFitsThePolicyLimitWithItsEnvelope(t *testing.T) {
	fakeLongExecReader(t)
	cfg := config.ProcessExecConfig{Enabled: true, Sources: []string{execSourceSecurity}, MaxEvents: 2000, MaxBytes: 2 << 20}
	r := CollectProcessExec(context.Background(), cfg, nil)
	size := marshalExecBatch(t, r)
	t.Logf("records %d payload bytes %d limit %d", len(r.Metrics), size, cfg.MaxBytes)
	if size > cfg.MaxBytes || len(r.Metrics) < 500 {
		t.Fatalf("payload %d bytes for %d records, limit %d", size, len(r.Metrics), cfg.MaxBytes)
	}
	// The bookmark is the last record taken, so the next read continues there.
	if got, want := r.EventCursors[execQueries(cfg)[0].Key], fmt.Sprintf("b%d", len(r.Metrics)); got != want {
		t.Fatalf("cursor %q, want %q", got, want)
	}
}

func TestExecBatchFitsTheSmallerAgentLimit(t *testing.T) {
	fakeLongExecReader(t)
	cfg := config.ProcessExecConfig{Enabled: true, Sources: []string{execSourceSecurity}, MaxEvents: 2000, MaxBytes: 2 << 20}
	const agentLimit = 300 * 1024
	r := CollectProcessExecWithin(context.Background(), cfg, nil, agentLimit)
	if size := marshalExecBatch(t, r); size > agentLimit || len(r.Metrics) == 0 {
		t.Fatalf("payload %d bytes for %d records, agent limit %d", size, len(r.Metrics), agentLimit)
	}
}

func TestTrimProcessExecMovesTheBookmarkBack(t *testing.T) {
	fakeLongExecReader(t)
	cfg := config.ProcessExecConfig{Enabled: true, Sources: []string{execSourceSecurity}, MaxEvents: 100}
	key := execQueries(cfg)[0].Key
	r := CollectProcessExec(context.Background(), cfg, map[string]string{key: "start"})
	if len(r.Metrics) < 20 {
		t.Fatalf("only %d records", len(r.Metrics))
	}
	r.TrimProcessExec(10)
	if len(r.Metrics) != 10 || r.EventCursors[key] != "b10" {
		t.Fatalf("after trim: %d records, cursor %q", len(r.Metrics), r.EventCursors[key])
	}
	r.TrimProcessExec(0)
	if len(r.Metrics) != 0 || r.EventCursors[key] != "start" {
		t.Fatalf("trim to none must keep the previous bookmark: %d, %q", len(r.Metrics), r.EventCursors[key])
	}
}
