package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestInactiveReplayOnlyDrainsStoredFiles(t *testing.T) {
	for _, role := range []string{"agents", "ncm", "apm", "invalid"} {
		if replayRole(role) {
			t.Fatal("cannot replay an interactive role")
		}
	}
	for _, role := range []string{"discovery", "interfaces", "syslog", "traps", "sflow", "netflow"} {
		if !replayRole(role) {
			t.Fatal("missing telemetry role")
		}
	}
	w := &worker{dir: t.TempDir(), role: "syslog", grant: roleGrant{Replay: true, Paired: true}}
	for _, item := range []string{"a.batch", "b.batch.corrupt", "c.batch.rejected"} {
		if err := os.WriteFile(filepath.Join(w.dir, item), []byte("test"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := w.collect(ctx); err != nil {
		t.Fatal(err)
	}
	report := w.report()
	if report.Queued != 4 || report.Quarantined != 8 || w.bytes.Load() != 12 || !report.Replay {
		t.Fatalf("incorrect disk accounting: %+v", report)
	}
}
