package collectors

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"testing"

	"zenplus-agent/internal/config"
)

func filterCfg(filters ...config.EventLogFilter) config.EventLogConfig {
	return config.EventLogConfig{Filters: &filters}
}

func TestPlainFiltersKeepTheirQueriesAndBookmarks(t *testing.T) {
	// Agents before 1.16.0 built exactly these strings; a changed string would
	// orphan every bookmark on upgrade.
	queries, err := detailQueries(filterCfg(
		config.EventLogFilter{Channel: "System", Levels: []string{"error"}},
		config.EventLogFilter{Channel: "Security", Levels: []string{"audit"}, IDs: []int{4625, 4740}},
	))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"*[System[Level=2]]": "System",
		"*[System[Level=0 and (EventID=4625 or EventID=4740)]]": "Security",
	}
	for _, q := range queries[1:] {
		channel, ok := want[q.XPath]
		if !ok || channel != q.Channel {
			t.Fatalf("query changed: %q", q.XPath)
		}
		sum := sha256.Sum256([]byte(q.Channel + "\x00" + q.XPath))
		if q.Key != hex.EncodeToString(sum[:]) {
			t.Fatalf("bookmark key changed for %q", q.XPath)
		}
	}
	counts, _ := eventLogQueries(config.EventLogConfig{LookbackMinutes: 5, Filters: queriesFilters(
		config.EventLogFilter{Channel: "System", Levels: []string{"error"}, IDs: []int{7031}})})
	if counts[0].XPaths[0] != "*[System[Level=2 and TimeCreated[timediff(@SystemTime) <= 300000] and (EventID=7031)]]" {
		t.Fatalf("count query changed: %q", counts[0].XPaths[0])
	}
}

func queriesFilters(f ...config.EventLogFilter) *[]config.EventLogFilter { return &f }

func TestConditionsBecomeXPath(t *testing.T) {
	queries, err := detailQueries(filterCfg(
		config.EventLogFilter{Channel: "System", Levels: []string{"information"}, IDs: []int{19},
			Provider: "Microsoft-Windows-WindowsUpdateClient"},
		config.EventLogFilter{Channel: "Security", Levels: []string{"audit"}, IDs: []int{4625},
			Field: &config.EventFieldMatch{Name: "TargetUserName", Value: "Administrator"}},
		config.EventLogFilter{Channel: "Application", Levels: []string{"error"}, ExcludeIDs: []int{1000, 1001}},
	))
	if err != nil {
		t.Fatal(err)
	}
	got := []string{}
	for _, q := range queries[1:] {
		got = append(got, q.XPath)
	}
	want := []string{
		"*[System[Level=4 and Provider[@Name='Microsoft-Windows-WindowsUpdateClient'] and (EventID=19)]]",
		"*[System[Level=0 and (EventID=4625)]] and *[EventData[Data[@Name='TargetUserName']='Administrator']]",
		"*[System[Level=2 and (EventID!=1000 and EventID!=1001)]]",
	}
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("xpaths:\n%s\nwant:\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
	}
	// The first read adds its time window to the System part, never to EventData.
	if queries[2].System != "Level=0 and (EventID=4625)" || queries[2].Data != "Data[@Name='TargetUserName']='Administrator'" {
		t.Fatalf("parts = %q / %q", queries[2].System, queries[2].Data)
	}
}

func TestInvalidConditionsRejectTheList(t *testing.T) {
	bad := []config.EventLogFilter{
		{Channel: "System", Levels: []string{"error"}, Provider: "Evil' or '1'='1"},
		{Channel: "System", Levels: []string{"error"}, IDs: []int{1}, ExcludeIDs: []int{2}},
		{Channel: "System", Levels: []string{"error"}, ExcludeIDs: make([]int, 21)},
		{Channel: "System", Levels: []string{"error"}, Field: &config.EventFieldMatch{Name: "a b", Value: "x"}},
		{Channel: "System", Levels: []string{"error"}, Field: &config.EventFieldMatch{Name: "User", Value: ""}},
		{Channel: "System", Levels: []string{"error"}, Field: &config.EventFieldMatch{Name: "User", Value: `a"b`}},
		{Channel: "System", Levels: []string{"error"}, Message: "ab"},
		{Channel: "System", Levels: []string{"error"}, Message: " padded "},
	}
	for i, f := range bad {
		if _, err := detailQueries(filterCfg(f)); err == nil {
			t.Fatalf("case %d accepted: %+v", i, f)
		}
	}
}

func TestMessageConditionFiltersDetailedEventsOnly(t *testing.T) {
	filter := config.EventLogFilter{Channel: "Application", Levels: []string{"error"}, Message: "Access Denied"}
	counts, err := eventLogQueries(filterCfg(filter))
	if err != nil || len(counts) != 0 {
		t.Fatalf("summary counts must skip a message filter: %v %v", counts, err)
	}
	queries, _ := detailQueries(filterCfg(filter))
	plain, _ := detailQueries(filterCfg(config.EventLogFilter{Channel: "Application", Levels: []string{"error"}}))
	if queries[1].Key == plain[1].Key {
		t.Fatal("a message condition must have its own bookmark")
	}

	original := readDetailedEvents
	defer func() { readDetailedEvents = original }()
	readDetailedEvents = func(ctx context.Context, q detailQuery, cursor string, limit, messageBytes int) (detailRead, error) {
		if q.Channel != "Application" {
			return detailRead{}, nil
		}
		return detailRead{Events: []detailEvent{
			{Bookmark: "b1", Data: map[string]any{"event_uid": "u1", "message": "Login failed: ACCESS DENIED for user"}},
			{Bookmark: "b2", Data: map[string]any{"event_uid": "u2", "message": "Something else"}},
		}}, nil
	}
	r := Result{Inventory: map[string]any{}, Errors: map[string]string{}}
	collectEventDetails(context.Background(), filterCfg(filter), nil, &r)
	if len(r.Metrics) != 1 || r.Metrics[0].Data["event_uid"] != "u1" {
		t.Fatalf("metrics = %+v", r.Metrics)
	}
	if r.EventCursors[queries[1].Key] != "b2" {
		t.Fatal("the position must move past events that do not match")
	}
	statuses := r.Inventory["event_collection"].(map[string]any)["queries"].([]map[string]any)
	if statuses[1]["filtered"] != 1 || statuses[1]["collected"] != 1 {
		t.Fatalf("status = %v", statuses[1])
	}
}

func TestDomainControllerAuditBookmarkSurvivesInformationLevel(t *testing.T) {
	f := config.EventLogFilter{Channel: "Security", Levels: []string{"audit"}, IDs: []int{4625, 4740, 4720, 4726, 4728, 4732, 4756, 1102}}
	old, err := detailQueries(filterCfg(f))
	if err != nil {
		t.Fatal(err)
	}
	f.Levels = []string{"audit", "information"}
	updated, err := detailQueries(filterCfg(f))
	if err != nil {
		t.Fatal(err)
	}
	if len(updated) != 3 || old[1].Key != updated[1].Key || updated[2].Key == updated[1].Key || !strings.Contains(updated[2].XPath, "Level=4") {
		t.Fatal("expected the original audit bookmark and a distinct information query")
	}
}
