package agent

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/config"
	"zenplus-agent/internal/enroll"
	"zenplus-agent/internal/spool"
)

func TestFimPipelineKeepsTheBaselineWithItsBatches(t *testing.T) {
	dir := t.TempDir()
	store, err := spool.Open(filepath.Join(t.TempDir(), "fim.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	file := filepath.Join(dir, "default.aspx")
	os.WriteFile(file, []byte("v1"), 0o644)
	cfg := config.Default()
	cfg.Collectors.FileIntegrity = config.FileIntegrityConfig{Enabled: true,
		Paths: []config.FileIntegrityPath{{Path: dir, Recursive: true}}}
	start := func() *fimPipeline {
		p := newFimPipeline(store, t.Logf)
		entries, _ := store.StateEntries(collectors.FimStateBucket)
		p.engine = collectors.NewFimEngine(nil, nil, filepath.IsAbs) // test folders are not drive-letter paths
		p.engine.Load(entries)
		return p
	}
	p := start()
	if !p.run(context.Background(), cfg, enroll.Result{}, t.Logf) {
		t.Fatal("the first baseline is queued with its status")
	}
	entries, _ := store.StateEntries(collectors.FimStateBucket)
	if len(entries) < 2 { // the file and the folder mark
		t.Fatalf("baseline not stored: %v", entries)
	}
	recs, _ := store.Peek(10)
	var batch struct {
		Metrics   []map[string]any `json:"metrics"`
		Inventory map[string]any   `json:"inventory"`
	}
	json.Unmarshal(recs[0].Payload, &batch)
	if len(batch.Metrics) != 0 || batch.Inventory["file_integrity"] == nil {
		t.Fatalf("baseline batch: %s", recs[0].Payload)
	}
	p.Close()

	// A change made while the agent was stopped is reported once after a start.
	os.WriteFile(file, []byte("tampered"), 0o644)
	p = start()
	if !p.run(context.Background(), cfg, enroll.Result{}, t.Logf) {
		t.Fatal("change not queued")
	}
	recs, _ = store.Peek(10)
	json.Unmarshal(recs[len(recs)-1].Payload, &batch)
	if len(batch.Metrics) != 1 || batch.Metrics[0]["kind"] != "file_event" ||
		!strings.Contains(string(recs[len(recs)-1].Payload), `"action":"modified"`) {
		t.Fatalf("modified not reported: %s", recs[len(recs)-1].Payload)
	}
	p.Close()
	p = start()
	p.run(context.Background(), cfg, enroll.Result{}, t.Logf)
	recs2, _ := store.Peek(10)
	for _, r := range recs2[len(recs):] {
		if strings.Contains(string(r.Payload), `"action"`) {
			t.Fatalf("a change already queued was reported again: %s", r.Payload)
		}
	}

	// Turned off: the baseline is forgotten.
	cfg.Collectors.FileIntegrity.Enabled = false
	p.run(context.Background(), cfg, enroll.Result{}, t.Logf)
	if entries, _ := store.StateEntries(collectors.FimStateBucket); len(entries) != 0 {
		t.Fatalf("baseline kept after turning off: %d entries", len(entries))
	}
	p.Close()
}
