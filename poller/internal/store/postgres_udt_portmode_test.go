package store

import (
	"context"
	"os"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/zenplus/poller/internal/checker/snmp"
)

// updatePortModes against a schema with migrate-219 (docs/interface-alert-targets.md):
// a mode changes only while the port is up, a down trunk keeps "trunk", and only up
// ports the snapshot no longer classifies become unknown.
//
// Run with: UDT_TEST_DSN="postgres://..." go test ./internal/store/ -run PortModes -v
// (the database needs the full migration set; everything is rolled back).
func TestUpdatePortModesKeepsDownPorts(t *testing.T) {
	dsn := os.Getenv("UDT_TEST_DSN")
	if dsn == "" {
		t.Skip("UDT_TEST_DSN not set")
	}
	ctx := context.Background()
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer pool.Close()
	tx, err := pool.Begin(ctx)
	if err != nil {
		t.Fatalf("begin: %v", err)
	}
	defer tx.Rollback(ctx)

	dev := uuid.New()
	if _, err := tx.Exec(ctx, `INSERT INTO devices (id, hostname, ip_address) VALUES ($1, 'sw', '192.0.2.99')`, dev); err != nil {
		t.Fatalf("device: %v", err)
	}
	// Ports 1-4 were trunks; 5 was access.
	if _, err := tx.Exec(ctx, `
		INSERT INTO udt_port_state (device_id, if_index, port_mode, port_mode_source)
		SELECT $1, i, CASE WHEN i = 5 THEN 'access' ELSE 'trunk' END, 'cisco_vtp' FROM generate_series(1, 6) i`, dev); err != nil {
		t.Fatalf("seed: %v", err)
	}
	if _, err := tx.Exec(ctx, `UPDATE udt_port_state SET port_mode = NULL, port_mode_source = NULL WHERE device_id = $1 AND if_index = 6`, dev); err != nil {
		t.Fatal(err)
	}
	modes := map[int]snmp.PortMode{
		1: {Mode: snmp.PortModeAccess, Source: snmp.PortModeSourceCisco}, // down: keeps trunk
		2: {Mode: snmp.PortModeAccess, Source: snmp.PortModeSourceCisco}, // up: becomes access
		// 3: down and unclassified: keeps trunk
		// 4: up and unclassified: becomes unknown
		5: {Mode: snmp.PortModeTrunk, Source: snmp.PortModeSourceQBridge}, // up: becomes trunk
		6: {Mode: snmp.PortModeTrunk, Source: snmp.PortModeSourceQBridge}, // down, unknown before: set
	}
	up := map[int]bool{2: true, 4: true, 5: true}
	if err := updatePortModes(ctx, tx, dev, modes, up); err != nil {
		t.Fatalf("updatePortModes: %v", err)
	}
	rows, err := tx.Query(ctx, `SELECT if_index, COALESCE(port_mode, '') FROM udt_port_state WHERE device_id = $1 ORDER BY if_index`, dev)
	if err != nil {
		t.Fatal(err)
	}
	got := map[int]string{}
	for rows.Next() {
		var i int
		var m string
		if err := rows.Scan(&i, &m); err != nil {
			t.Fatal(err)
		}
		got[i] = m
	}
	rows.Close()
	want := map[int]string{1: "trunk", 2: "access", 3: "trunk", 4: "", 5: "trunk", 6: "trunk"}
	for i, w := range want {
		if got[i] != w {
			t.Errorf("port %d: mode %q, want %q", i, got[i], w)
		}
	}
}
