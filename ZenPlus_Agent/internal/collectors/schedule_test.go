package collectors

import (
	"testing"
	"time"
)

func TestDueHonoursInterval(t *testing.T) {
	ResetSchedule()
	start := time.Now().UTC()
	if !due("inventory", 3600, start) {
		t.Fatal("first tick should always run so a fresh agent reports immediately")
	}
	if due("inventory", 3600, start.Add(time.Minute)) {
		t.Fatal("collector ran again well inside its 1h interval")
	}
	if !due("inventory", 3600, start.Add(61*time.Minute)) {
		t.Fatal("collector did not run after its interval elapsed")
	}
}

func TestDueAllowsBoundedTickJitterWithoutAdvancingSchedule(t *testing.T) {
	ResetSchedule()
	start := time.Unix(1000, 0)
	for _, ms := range []int{0, 29960, 59980, 89800} {
		if !due("cpu", 30, start.Add(time.Duration(ms)*time.Millisecond)) {
			t.Fatalf("missed CPU tick at %d ms", ms)
		}
	}
	if due("cpu", 30, start.Add(119600*time.Millisecond)) {
		t.Fatal("early runs accumulated into an early sample")
	}
	if !due("cpu", 30, start.Add(120*time.Second)) {
		t.Fatal("missed scheduled sample")
	}
}

func TestDueZeroIntervalRunsEveryTick(t *testing.T) {
	ResetSchedule()
	now := time.Now().UTC()
	for i := 0; i < 3; i++ {
		if !due("cpu", 0, now.Add(time.Duration(i)*time.Second)) {
			t.Fatalf("tick %d: interval<=0 must run every tick", i)
		}
	}
}

func TestResetScheduleClearsHistory(t *testing.T) {
	ResetSchedule()
	now := time.Now().UTC()
	due("process", 600, now)
	if due("process", 600, now.Add(time.Minute)) {
		t.Fatal("expected suppression inside the interval")
	}
	ResetSchedule()
	if !due("process", 600, now.Add(time.Minute)) {
		t.Fatal("a policy change must let new intervals take effect immediately")
	}
}
