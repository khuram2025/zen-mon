package agent

import (
	"encoding/json"
	"path/filepath"
	"testing"
	"time"
	"zenplus-agent/internal/collectors"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/enroll"
	"zenplus-agent/internal/identity"
	"zenplus-agent/internal/model"
	"zenplus-agent/internal/spool"
)

func TestShutdownEvidenceIsSpooledAsItsOwnBatch(t *testing.T) {
	store, err := spool.Open(filepath.Join(t.TempDir(), "spool.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if _, err := store.EnqueueWithEventCursors("collection", []byte(`{"metrics":[]}`), 0, map[string]string{"q": "cursor"}); err != nil {
		t.Fatal(err)
	}
	enrollment := enroll.Result{Identity: identity.Identity{AgentID: "agent-1", ServerID: "server-1"}}
	metric := model.Metric{Kind: "event_detail", Timestamp: time.Now().UTC(), Data: map[string]any{"event_id": 13}}
	if err := enqueueMetrics(config.Default(), store, enrollment, []model.Metric{metric}); err != nil {
		t.Fatal(err)
	}
	records, err := store.Peek(10)
	if err != nil || len(records) != 2 {
		t.Fatalf("records=%v err=%v", records, err)
	}
	var batch model.Batch
	if err := json.Unmarshal(records[1].Payload, &batch); err != nil {
		t.Fatal(err)
	}
	if batch.AgentID != "agent-1" || batch.ServerID != "server-1" || len(batch.Metrics) != 1 ||
		batch.Metrics[0].Kind != "event_detail" || batch.SequenceEnd != batch.SequenceStart || batch.Health.Status != "ok" {
		t.Fatalf("batch = %+v", batch)
	}
	// Spooling shutdown evidence must not move the event-log checkpoints.
	cursors, err := store.EventCursors()
	if err != nil || cursors["q"] != "cursor" {
		t.Fatalf("cursors=%v err=%v", cursors, err)
	}
}

func TestOnlyLinuxAdvertisesSystemdServices(t *testing.T) {
	if got := platformCapabilities("linux"); len(got) != 2 || got[0] != systemdServicesCapability || got[1] != "linux_self_update_v1" {
		t.Fatalf("linux capabilities = %v", got)
	}
	if got := platformCapabilities("windows"); len(got) != 5 || got[0] != processExecCapability || got[1] != collectors.FileCheckCapability ||
		got[2] != collectors.FileCheckV2Capability || got[3] != collectors.PatchInventoryCapability ||
		got[4] != collectors.FileIntegrityCapability {
		t.Fatalf("windows capabilities = %v", got)
	}
	for _, goos := range []string{"darwin"} {
		if got := platformCapabilities(goos); len(got) != 0 {
			t.Fatalf("%s capabilities = %v", goos, got)
		}
	}
}
