package spool

import (
	"path/filepath"
	"strings"
	"testing"
)

func TestEventCheckpointAndBatchPersistTogether(t *testing.T) {
	path := filepath.Join(t.TempDir(), "events.db")
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.EnqueueWithEventCursors("events", []byte(`{"event":1}`), 1024, map[string]string{"system": "bookmark-1"}); err != nil {
		t.Fatal(err)
	}
	s.Close()
	s, err = Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	cursors, err := s.EventCursors()
	if err != nil {
		t.Fatal(err)
	}
	records, err := s.Peek(10)
	if err != nil {
		t.Fatal(err)
	}
	if cursors["system"] != "bookmark-1" || len(records) != 1 {
		t.Fatal("atomic event state lost on restart")
	}
	if _, err = s.EnqueueWithEventCursors("overflow", []byte(`{"event":2}`), 12, map[string]string{"system": "bookmark-2"}); err == nil {
		t.Fatal("overflow should apply backpressure")
	}
	cursors, _ = s.EventCursors()
	records, _ = s.Peek(10)
	if cursors["system"] != "bookmark-1" || len(records) != 1 || records[0].BatchID != "events" {
		t.Fatal("full spool pruned data or advanced checkpoint")
	}
}

func TestStateCommitsWithItsBatchOnly(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "state.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	if err := store.ApplyState(StateChange{Bucket: "fim", Put: map[string][]byte{"a": []byte("1"), "b": []byte("2")}}); err != nil {
		t.Fatal(err)
	}
	if _, err := store.EnqueueWithState("b1", []byte(`{"x":1}`), 1<<20, StateChange{Bucket: "fim", Put: map[string][]byte{"c": []byte("3")}, Delete: []string{"a"}}); err != nil {
		t.Fatal(err)
	}
	got, _ := store.StateEntries("fim")
	if len(got) != 2 || string(got["b"]) != "2" || string(got["c"]) != "3" {
		t.Fatalf("state after batch: %v", got)
	}
	// A full queue refuses the batch and leaves the state where it was.
	if _, err := store.EnqueueWithState("b2", []byte(`{"padding":"`+strings.Repeat("p", 64)+`"}`), 32, StateChange{Bucket: "fim", Delete: []string{"b"}}); err == nil {
		t.Fatal("over the limit must be refused")
	}
	if got, _ := store.StateEntries("fim"); string(got["b"]) != "2" {
		t.Fatalf("refused batch moved the state: %v", got)
	}
	if err := store.ApplyState(StateChange{Bucket: "fim", Reset: true, Put: map[string][]byte{"z": nil}}); err != nil {
		t.Fatal(err)
	}
	if got, _ := store.StateEntries("fim"); len(got) != 1 {
		t.Fatalf("reset: %v", got)
	}
	if err := store.ApplyState(StateChange{Bucket: "meta"}); err == nil {
		t.Fatal("reserved bucket names are refused")
	}
	if got, _ := store.StateEntries("missing"); len(got) != 0 {
		t.Fatal("missing bucket is empty")
	}
}
