package agent

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/spool"
)

func resetLosses() {
	losses.Lock()
	losses.since = time.Now().UTC()
	losses.payloadTooLarge, losses.spoolFull, losses.pruned, losses.quarantined = 0, 0, 0, 0
	losses.lastAt, losses.last = nil, ""
	losses.Unlock()
}

// D9: data the agent drops is counted and dated, not only logged.
func TestLossCountersCombineAgentAndSpool(t *testing.T) {
	resetLosses()
	store, err := spool.Open(filepath.Join(t.TempDir(), "spool.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	now := time.Date(2026, 12, 10, 8, 0, 0, 0, time.UTC)
	noteLoss(lossPayloadTooLarge, now)
	noteLoss(lossSpoolFull, now.Add(time.Second))
	got := lossCounters(store, now.Add(2*time.Second))
	if got.PayloadTooLarge != 1 || got.SpoolFull != 1 || got.Pruned != 0 || got.Quarantined != 0 {
		t.Fatalf("%+v", got)
	}
	if got.LastLoss != lossSpoolFull || !got.LastLossAt.Equal(now.Add(time.Second)) {
		t.Fatalf("%+v", got)
	}

	// Three 100-byte batches in a 250-byte spool: the oldest is pruned unsent.
	for _, id := range []string{"a", "b", "c"} {
		if _, err := store.Enqueue(id, []byte(`{"p":"`+strings.Repeat("x", 92)+`"}`), 250); err != nil {
			t.Fatal(err)
		}
	}
	key := mustOldestKey(t, store)
	if err := store.Quarantine(key, now, "422 refused"); err != nil {
		t.Fatal(err)
	}
	if err := store.Quarantine(key, now, "422 refused"); err != nil {
		t.Fatal("a repeated quarantine is idempotent")
	}
	later := now.Add(time.Minute)
	got = lossCounters(store, later)
	if got.Pruned != 1 || got.Quarantined != 1 {
		t.Fatalf("spool losses %+v", got)
	}
	if got.LastLoss != lossQuarantined || !got.LastLossAt.Equal(later) {
		t.Fatalf("spool loss dated when first seen: %+v", got)
	}
	again := lossCounters(store, later.Add(time.Minute))
	if !again.LastLossAt.Equal(later) {
		t.Fatal("an unchanged count is no new loss")
	}
}

func mustOldestKey(t *testing.T, store *spool.Store) uint64 {
	t.Helper()
	recs, err := store.Peek(1)
	if err != nil || len(recs) != 1 {
		t.Fatal(recs, err)
	}
	return recs[0].Key
}

func TestCollectionStatusBlock(t *testing.T) {
	resetLosses()
	collectors.ResetStatus()
	block := collectionStatus(context.Background(), nil, time.Now().UTC())
	if block.Collectors == nil || block.MissingChannels == nil || block.Prerequisites == nil {
		t.Fatalf("lists are sent empty, never null: %+v", block)
	}
	if block.CheckedAt != nil {
		t.Fatal("not checked yet")
	}
}
