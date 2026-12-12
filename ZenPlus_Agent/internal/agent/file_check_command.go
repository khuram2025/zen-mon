package agent

import (
	"context"
	"sync/atomic"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

// The on-demand file check (docs/file-check.md) runs outside the heartbeat
// loop, one at a time, with a deadline: the command's expiry, at most
// fileCheckDeadline. A second check while one runs is answered
// could_not_check at once (never queued unboundedly, never "not found").
const fileCheckDeadline = 10 * time.Minute

var fileCheckRunning atomic.Bool

type commandResultSender interface {
	SendCommandResult(ctx context.Context, id string, result model.CommandResult) error
}

func startFileCheck(ctx context.Context, cmd model.Command, local config.FileCheckConfig, up commandResultSender, logf func(string, ...any)) {
	if !fileCheckRunning.CompareAndSwap(false, true) {
		send(ctx, up, cmd.ID, busyFileCheck(cmd), logf)
		return
	}
	go func() {
		defer fileCheckRunning.Store(false)
		send(ctx, up, cmd.ID, runFileCheck(ctx, cmd, local, time.Now()), logf)
	}()
}

func runFileCheck(ctx context.Context, cmd model.Command, local config.FileCheckConfig, now time.Time) model.CommandResult {
	deadline := now.Add(fileCheckDeadline)
	if cmd.ExpiresAt != nil && cmd.ExpiresAt.Before(deadline) {
		deadline = *cmd.ExpiresAt
	}
	if !now.Before(deadline) {
		return model.CommandResult{Success: false, ErrorMessage: "command expired before execution"}
	}
	paths, ok := fileCheckPaths(cmd.Params)
	keys, keysOK := fileCheckRegistry(cmd.Params)
	if !ok || !keysOK || len(paths)+len(keys) == 0 {
		return model.CommandResult{Success: false, ErrorMessage: "file_check needs params.paths and/or params.registry: up to 10 each"}
	}
	checkCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	out := map[string]any{"files": collectors.CheckFiles(checkCtx, paths, fileCheckHashes(cmd.Params), local)}
	if len(keys) > 0 {
		out["registry"] = collectors.CheckRegistry(checkCtx, keys, local)
	}
	out["checked_at"] = time.Now().UTC().Format(time.RFC3339)
	return model.CommandResult{Success: true, Output: out}
}

// fileCheckRegistry: params.registry = [{"key": "HKLM\\...", "value": "..."}] (1.18.0).
func fileCheckRegistry(params map[string]any) ([]collectors.RegistryCheck, bool) {
	raw, present := params["registry"]
	if !present {
		return nil, true
	}
	list, _ := raw.([]any)
	if len(list) > collectors.FileCheckMaxPaths {
		return nil, false
	}
	out := make([]collectors.RegistryCheck, 0, len(list))
	for _, v := range list {
		m, ok := v.(map[string]any)
		key, _ := m["key"].(string)
		value, _ := m["value"].(string)
		if !ok || key == "" {
			return nil, false
		}
		out = append(out, collectors.RegistryCheck{Key: key, Value: value})
	}
	return out, true
}

func busyFileCheck(cmd model.Command) model.CommandResult {
	paths, _ := fileCheckPaths(cmd.Params)
	const busy = "limit: another file check is running on this server"
	now := time.Now().UTC().Format(time.RFC3339)
	files := make([]collectors.FileCheckResult, 0, len(paths))
	for _, p := range paths {
		files = append(files, collectors.FileCheckResult{Path: p, State: collectors.FileCouldNotCheck, Reason: busy, CheckedAt: now})
	}
	keys, _ := fileCheckRegistry(cmd.Params)
	registry := make([]collectors.RegistryResult, 0, len(keys))
	for _, k := range keys {
		registry = append(registry, collectors.RegistryResult{Key: k.Key, Value: k.Value, State: collectors.FileCouldNotCheck, Reason: busy, CheckedAt: now})
	}
	return model.CommandResult{Success: true, Output: map[string]any{"files": files, "registry": registry, "checked_at": now}}
}

func fileCheckPaths(params map[string]any) ([]string, bool) {
	raw, _ := params["paths"].([]any)
	if len(raw) > collectors.FileCheckMaxPaths {
		return nil, false
	}
	out := make([]string, 0, len(raw))
	for _, v := range raw {
		s, ok := v.(string)
		if !ok || s == "" {
			return nil, false
		}
		out = append(out, s)
	}
	return out, true
}

// fileCheckHashes: params.hashes may ask for "sha1" and/or "md5" (matching
// indicators only); anything else is ignored.
func fileCheckHashes(params map[string]any) collectors.FileCheckHashes {
	var out collectors.FileCheckHashes
	raw, _ := params["hashes"].([]any)
	for _, v := range raw {
		switch v {
		case "sha1":
			out.SHA1 = true
		case "md5":
			out.MD5 = true
		}
	}
	return out
}

func send(ctx context.Context, up commandResultSender, id string, result model.CommandResult, logf func(string, ...any)) {
	sendCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()
	if err := up.SendCommandResult(sendCtx, id, result); err != nil {
		logf("command result failed command_id=%s: %v", id, err)
	}
}
