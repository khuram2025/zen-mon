package agent

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"zenplus-agent/internal/client"
	"zenplus-agent/internal/selfupdate"
)

func writeAttempt(t *testing.T, dir string, a updateAttempt) {
	t.Helper()
	tr := &updateTracker{statePath: filepath.Join(dir, "state", "update-attempt.json")}
	tr.save(a)
}

func TestPreviousAttemptOutcomeAfterRestart(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "logs", "update-1.15.0.log")
	if err := os.MkdirAll(filepath.Dir(logPath), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(logPath, []byte("Installing ZenPlus Agent 1.15.0\r\nSetup failed: service did not start\r\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// The new version is running: the attempt succeeded and is cleared.
	writeAttempt(t, dir, updateAttempt{TargetVersion: "1.15.0", FromVersion: "1.14.0", StartedAt: time.Now(), SetupLaunched: true})
	tr := newUpdateTracker(filepath.Join(dir, "state"), filepath.Join(dir, "logs"), "1.15.0")
	if s := tr.Status(); s == nil || s.State != "succeeded" || s.FromVersion != "1.14.0" {
		t.Fatalf("status after successful upgrade = %+v", s)
	}
	if _, ok := tr.load(); ok {
		t.Fatal("successful attempt record was not removed")
	}

	// Still the old version after Setup ran: it rolled back.
	writeAttempt(t, dir, updateAttempt{TargetVersion: "1.15.0", FromVersion: "1.14.0", StartedAt: time.Now(), SetupLaunched: true, LogPath: logPath})
	tr = newUpdateTracker(filepath.Join(dir, "state"), filepath.Join(dir, "logs"), "1.14.0")
	s := tr.Status()
	if s == nil || s.State != "failed" || !strings.Contains(s.Error, "service did not start") {
		t.Fatalf("rolled-back upgrade status = %+v", s)
	}
}

func TestRequestRefusesDowngradeAndRespectsCooldown(t *testing.T) {
	dir := t.TempDir()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, `{"detail":"No full package published"}`, http.StatusNotFound)
	}))
	defer server.Close()
	// Neither the appliance nor the public channel publishes the target. The
	// real lookup would also ask the public update site; the test must not
	// depend on that site, so the lookup is replaced and counted.
	var requests atomic.Int32
	previous := fetchPublishedVersion
	fetchPublishedVersion = func(_ context.Context, _ *client.Client, _, flavor, version string) (selfupdate.Manifest, error) {
		requests.Add(1)
		return selfupdate.Manifest{}, fmt.Errorf("%w (%s %s): No full package published", selfupdate.ErrVersionUnavailable, flavor, version)
	}
	t.Cleanup(func() { fetchPublishedVersion = previous })
	api, err := client.New(server.URL, "", true, "agent", "key")
	if err != nil {
		t.Fatal(err)
	}
	tr := newUpdateTracker(filepath.Join(dir, "state"), filepath.Join(dir, "logs"), "1.14.0")
	logf := func(string, ...any) {}

	_ = tr.Request(context.Background(), api, "stable", "1.13.0", false, logf)
	if s := tr.Status(); s == nil || s.State != "failed" || !strings.Contains(s.Error, "downgrade") {
		t.Fatalf("downgrade status = %+v", s)
	}

	_ = tr.Request(context.Background(), api, "stable", "9.9.9", false, logf)
	waitFor(t, func() bool { s := tr.Status(); return s != nil && s.State == "failed" && s.TargetVersion == "9.9.9" })
	if !strings.Contains(tr.Status().Error, "not published") {
		t.Fatalf("unpublished version error = %q", tr.Status().Error)
	}
	first := requests.Load()
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })

	// The same target within the cooldown is not retried on every heartbeat.
	if err := tr.Request(context.Background(), api, "stable", "9.9.9", false, logf); err != errRetryCooldown {
		t.Fatalf("retry within cooldown returned %v", err)
	}
	time.Sleep(100 * time.Millisecond)
	if requests.Load() != first {
		t.Fatal("failed upgrade was retried within the cooldown")
	}

	// It is retried once the cooldown has passed.
	// An operator asking explicitly retries at once.
	if err := tr.Request(context.Background(), api, "stable", "9.9.9", true, logf); err != nil {
		t.Fatal(err)
	}
	waitFor(t, func() bool { return requests.Load() > first })
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })
	second := requests.Load()

	// And the heartbeat retries once the cooldown has passed.
	tr.now = func() time.Time { return time.Now().UTC().Add(updateRetryCooldown + time.Minute) }
	_ = tr.Request(context.Background(), api, "stable", "9.9.9", false, logf)
	waitFor(t, func() bool { return requests.Load() > second })
	// Receiving the HTTP request does not mean the worker finished persisting
	// its failure. Let it finish before TempDir cleanup removes the state tree.
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("condition not met in time")
}

func TestUpgradeDuplicateWhileDownloadingAndStartingSetup(t *testing.T) {
	dir := t.TempDir()
	tr := newUpdateTracker(dir, dir, "1.19.0")
	logf := func(string, ...any) {}
	started, release := make(chan struct{}), make(chan struct{})
	var calls atomic.Int32
	fetch := func() (selfupdate.Manifest, error) {
		if calls.Add(1) == 1 {
			close(started)
			<-release
		}
		return selfupdate.Manifest{LatestVersion: "1.19.1"}, nil
	}
	apply := func(selfupdate.Manifest, string) error { return nil }
	request := func(kind, target string) error {
		return tr.start(context.Background(), updateAttempt{
			Kind: kind, TargetVersion: target, TargetFlavor: selfupdate.FlavorFull,
		}, true, logf, fetch, apply)
	}
	if err := request(changeUpgrade, "1.19.1"); err != nil {
		t.Fatal(err)
	}
	<-started
	duplicate := request(changeUpgrade, "1.19.1")
	conflict := request(changeUpgrade, "1.19.2")
	profile := request(changeProfile, "1.19.1")
	close(release)
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })
	if duplicate != nil || conflict != errChangeInProgress || profile != errChangeInProgress {
		t.Fatalf("duplicate=%v, different version=%v, profile=%v", duplicate, conflict, profile)
	}
	// The launcher has returned, but Setup has not stopped the service yet.
	if err := request(changeUpgrade, "1.19.1"); err != nil {
		t.Fatal(err)
	}
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })
	if calls.Load() != 1 || tr.Status().State != "installing" {
		t.Fatalf("fetch count=%d, status=%+v", calls.Load(), tr.Status())
	}
	// A stalled launcher must not block an explicit retry indefinitely.
	tr.now = func() time.Time { return time.Now().UTC().Add(5 * time.Minute) }
	if err := request(changeUpgrade, "1.19.1"); err != nil {
		t.Fatal(err)
	}
	waitFor(t, func() bool { tr.mu.Lock(); defer tr.mu.Unlock(); return !tr.inFlight })
	if calls.Load() != 2 {
		t.Fatal("explicit retry did not run after the setup window")
	}
}
