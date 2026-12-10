package collectors

import (
	"testing"
	"time"
)

func TestAuditpolInclusion(t *testing.T) {
	header := "Machine Name,Policy Target,Subcategory,Subcategory GUID,Inclusion Setting,Exclusion Setting\r\n"
	cases := map[string]string{
		header + "WEB01,System,Process Creation,{0CCE922B-69AE-11D9-BED3-505054503030},Success,\r\n":             "ok",
		header + "WEB01,System,Process Creation,{0CCE922B-69AE-11D9-BED3-505054503030},Success and Failure,\r\n": "ok",
		header + "WEB01,System,Process Creation,{0CCE922B-69AE-11D9-BED3-505054503030},No Auditing,\r\n":         "missing",
		header + "WEB01,System,Erstellen,{0CCE922B-69AE-11D9-BED3-505054503030},Keine Überwachung,\r\n":          "unknown",
		"garbage": "unknown",
	}
	for out, want := range cases {
		if got, _ := auditpolInclusion(out); got != want {
			t.Errorf("%q: got %s want %s", out, got, want)
		}
	}
}

const w32tmSynced = `Leap Indicator: 0(no warning)
Stratum: 3 (secondary reference - syncd by (S)NTP)
Precision: -23 (119.209ns per tick)
Last Successful Sync Time: 12/10/2026 9:15:03 AM
Source: dc01.corp.example
Poll Interval: 10 (1024s)
`

func TestWindowsTimeSource(t *testing.T) {
	ts := windowsTimeSource("NT5DS", "", parseW32tmStatus(w32tmSynced), time.UTC)
	if ts.Source != "dc01.corp.example" || ts.Type != "NT5DS" || ts.Synchronized == nil || !*ts.Synchronized {
		t.Fatalf("%+v", ts)
	}
	if ts.LastSync == nil || !ts.LastSync.Equal(time.Date(2026, 12, 10, 9, 15, 3, 0, time.UTC)) {
		t.Fatalf("last sync %v", ts.LastSync)
	}
	free := windowsTimeSource("NTP", "time.windows.com,0x9", parseW32tmStatus("Leap Indicator: 3(not synchronized)\nSource: Free-running System Clock\nLast Successful Sync Time: unspecified\n"), time.UTC)
	if free.Synchronized == nil || *free.Synchronized || free.LastSync != nil || free.Detail == "" {
		t.Fatalf("%+v", free)
	}
	off := windowsTimeSource("NoSync", "", parseW32tmStatus(""), time.UTC)
	if off.Synchronized == nil || *off.Synchronized {
		t.Fatalf("NoSync is not synchronized: %+v", off)
	}
	// A localised w32tm: nothing understood, so unknown rather than "in sync".
	local := windowsTimeSource("NT5DS", "", parseW32tmStatus("Quelle: dc01\n"), time.UTC)
	if local.Synchronized != nil || local.Detail == "" {
		t.Fatalf("%+v", local)
	}
}

func TestTimedatectlTimeSource(t *testing.T) {
	ts := timedatectlTimeSource("NTP=yes\nNTPSynchronized=yes\n", "ServerName=ntp.ubuntu.com\nServerAddress=185.125.190.56\n")
	if ts.Source != "ntp.ubuntu.com" || ts.Synchronized == nil || !*ts.Synchronized {
		t.Fatalf("%+v", ts)
	}
	off := timedatectlTimeSource("NTP=no\nNTPSynchronized=no\n", "")
	if off.Type != "none" || off.Synchronized == nil || *off.Synchronized {
		t.Fatalf("%+v", off)
	}
	unknown := timedatectlTimeSource("", "")
	if unknown.Synchronized != nil {
		t.Fatalf("%+v", unknown)
	}
}
