package main

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestCollectorRelayAllowlist(t *testing.T) {
	tests := []struct {
		role, method, path string
		ok                 bool
	}{
		{"apm", "POST", "/v1/traces", true},
		{"agents", "POST", "/api/v1/agents/heartbeat", true},
		{"agents", "GET", "/api/v1/agents/packages/linux/versions/1.2.3", true},
		{"agents", "POST", "/api/v1/agents/packages/linux/versions/1.2.3", false},
		{"agents", "GET", "/api/v1/agents/../system/health", false},
		{"agents", "POST", "/api/v1/sensors", false},
		{"apm", "POST", "/api/v1/agents/heartbeat", false},
		{"agents", "POST", "/api/v1/agents/commands/abc/result", false},
	}
	for _, tc := range tests {
		if relayAllowed(tc.role, tc.method, tc.path) != tc.ok {
			t.Error(tc.path)
		}
	}
}
func TestCollectorDurableScope(t *testing.T) {
	key, _ := aes.NewCipher(make([]byte, 32))
	a, _ := cipher.NewGCM(key)
	w := worker{role: "syslog", grant: roleGrant{Site: "test"}, cipher: a}
	b := block{Site: "test", ID: "1", Records: []observation{{Data: map[string]any{"message": "private fixture"}}}}
	encoded, e := w.seal(b)
	if e != nil || bytes.Contains(encoded, []byte("private fixture")) {
		t.Fatal("seal")
	}
	if _, e = w.open(encoded); e != nil {
		t.Fatal(e)
	}
	w.grant.Site = "other"
	if _, e = w.open(encoded); e == nil {
		t.Fatal("cross site")
	}
	w.grant.Site = "test"
	w.role = "interfaces"
	if _, e = w.open(encoded); e == nil {
		t.Fatal("cross channel")
	}
}
func TestCollectorCounterReset(t *testing.T) {
	now := time.Now()
	prev := previousPort{now, 500, 500, 42, "wan"}
	for _, tc := range []struct {
		next previousPort
		ok   bool
	}{
		{previousPort{now.Add(time.Second), 625, 625, 42, "wan"}, true},
		{previousPort{now.Add(time.Second), 2, 1000, 42, "wan"}, false},
		{previousPort{now.Add(time.Second), 625, 625, 43, "wan"}, false},
		{previousPort{now, 625, 625, 42, "wan"}, false},
		{previousPort{now.Add(time.Second), 625, 625, 42, "different"}, false},
	} {
		row := map[string]any{}
		addRates(prev, tc.next, row)
		v, ok := row["in_bps"]
		if ok != tc.ok || (ok && v != float64(1000)) {
			t.Fatal(row)
		}
	}
}
func TestCollectorLogsAndBackpressure(t *testing.T) {
	w := worker{role: "syslog", records: make(chan observation, 1)}
	w.logEvent("127.0.0.1", []byte("Authorization: Bearer test-fixture"))
	v := <-w.records
	b, _ := json.Marshal(v)
	if strings.Contains(string(b), "test-fixture") {
		t.Fatal("log leak")
	}
	w.role = "interfaces"
	w.emit("a", nil)
	done := make(chan struct{})
	go func() { w.emit("b", nil); close(done) }()
	time.Sleep(5 * time.Millisecond)
	<-w.records
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("stalled")
	}
	if w.loss.Load() != 0 || len(w.records) != 1 {
		t.Fatal("poll dropped")
	}
}
