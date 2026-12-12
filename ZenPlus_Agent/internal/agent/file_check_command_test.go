package agent

import (
	"context"
	"sync"
	"testing"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

type recordingSender struct {
	mu      sync.Mutex
	results map[string]model.CommandResult
	done    chan string
}

func (r *recordingSender) SendCommandResult(_ context.Context, id string, result model.CommandResult) error {
	r.mu.Lock()
	r.results[id] = result
	r.mu.Unlock()
	r.done <- id
	return nil
}

func TestFileCheckCommand(t *testing.T) {
	now := time.Date(2026, 12, 12, 8, 0, 0, 0, time.UTC)
	past := now.Add(-time.Minute)
	if r := runFileCheck(context.Background(), model.Command{ExpiresAt: &past, Params: map[string]any{"paths": []any{`C:\x.exe`}}}, config.FileCheckConfig{}, now); r.Success {
		t.Fatal("an expired check must not run")
	}
	for _, params := range []map[string]any{{}, {"paths": []any{}}, {"paths": []any{1}}, {"paths": make([]any, 11)},
		{"registry": []any{"HKLM\\x"}}, {"registry": []any{map[string]any{"value": "v"}}}, {"registry": make([]any, 11)}} {
		if r := runFileCheck(context.Background(), model.Command{Params: params}, config.FileCheckConfig{}, now); r.Success {
			t.Fatalf("bad params accepted: %v", params)
		}
	}
	r := runFileCheck(context.Background(), model.Command{Params: map[string]any{"paths": []any{`\\srv\share\x.exe`}}}, config.FileCheckConfig{}, now)
	files := r.Output["files"].([]collectors.FileCheckResult)
	if !r.Success || files[0].State != collectors.FileCouldNotCheck {
		t.Fatalf("result %+v", r)
	}
}

func TestFileCheckRunsOneAtATime(t *testing.T) {
	up := &recordingSender{results: map[string]model.CommandResult{}, done: make(chan string, 2)}
	fileCheckRunning.Store(true) // one already running
	startFileCheck(context.Background(), model.Command{ID: "second", Params: map[string]any{"paths": []any{`C:\x.exe`}}},
		config.FileCheckConfig{}, up, t.Logf)
	<-up.done
	files := up.results["second"].Output["files"].([]collectors.FileCheckResult)
	if files[0].State != collectors.FileCouldNotCheck || files[0].CheckedAt == "" {
		t.Fatalf("a busy check could not check, never not_found: %+v", files)
	}
	r2 := runFileCheck(context.Background(), model.Command{Params: map[string]any{"registry": []any{map[string]any{"key": `HKLM\SOFTWARE\X`}}}},
		config.FileCheckConfig{}, time.Now())
	if !r2.Success || len(r2.Output["registry"].([]collectors.RegistryResult)) != 1 {
		t.Fatalf("registry-only check = %+v", r2)
	}
	if h := fileCheckHashes(map[string]any{"hashes": []any{"md5", "sha512", 3}}); h.SHA1 || !h.MD5 {
		t.Fatalf("hashes = %+v", h)
	}
	fileCheckRunning.Store(false)
	startFileCheck(context.Background(), model.Command{ID: "third", Params: map[string]any{"paths": []any{`relative.exe`}}},
		config.FileCheckConfig{}, up, t.Logf)
	if id := <-up.done; id != "third" {
		t.Fatal(id)
	}
	deadline := time.Now().Add(time.Second)
	for fileCheckRunning.Load() && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if fileCheckRunning.Load() {
		t.Fatal("the slot is released after a check")
	}
}
