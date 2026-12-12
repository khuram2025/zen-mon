package agent

import (
	"strings"
	"testing"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/config"
	"zenplus-agent/internal/enroll"
	"zenplus-agent/internal/model"
)

func TestExecHealthIsSentOnChangeAndPeriodically(t *testing.T) {
	m := &execHealthMemo{}
	inv := func(state string, collected int) map[string]any {
		return map[string]any{"process_execution": map[string]any{
			"command_line": "shape", "hash": true, "exits": false, "checked_at": time.Now().String(),
			"sources": []map[string]any{{"source": "security_4688", "state": state, "collected": collected, "gap": false}},
		}}
	}
	t0 := time.Date(2026, 12, 12, 8, 0, 0, 0, time.UTC)
	ok := execHealthKey(inv("ok", 0))
	if !m.due(ok, t0) {
		t.Fatal("the first status is always sent")
	}
	m.sent(ok, t0)
	// Counters and times are not health: an idle stream stays quiet...
	if m.due(execHealthKey(inv("ok", 3)), t0.Add(time.Minute)) {
		t.Fatal("a counter change alone must not queue a status batch")
	}
	// ...until the interval passes,
	if !m.due(ok, t0.Add(execHealthEvery)) {
		t.Fatal("an idle stream must still report its health periodically")
	}
	// and at once when a source changes state.
	if !m.due(execHealthKey(inv("absent", 0)), t0.Add(time.Minute)) {
		t.Fatal("a source that stops answering must be reported at once")
	}
}

func TestExecPayloadIsCutToARecordBoundary(t *testing.T) {
	cfg := config.Default()
	cfg.Collectors.ProcessExec = config.ProcessExecConfig{Enabled: true, MaxBytes: 2 << 20}
	cfg.Limits.MaxPayloadBytes = 64 * 1024 // tighter than the collector budgeted for
	r := collectors.Result{Metrics: []model.Metric{}, Inventory: map[string]any{}, Errors: map[string]string{}}
	for i := 0; i < 400; i++ {
		r.Metrics = append(r.Metrics, model.Metric{Kind: "process_exec", Timestamp: time.Now(), Data: map[string]any{"pad": strings.Repeat("x", 500)}})
	}
	payload, id, err := execPayload(cfg, enroll.Result{}, &r, time.Now())
	if err != nil || id == "" {
		t.Fatal(err)
	}
	if len(payload) > cfg.Limits.MaxPayloadBytes || len(r.Metrics) == 0 || len(r.Metrics) == 400 {
		t.Fatalf("payload %d bytes with %d records", len(payload), len(r.Metrics))
	}
}
