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
// "unavailable" at once (never queued unboundedly, never "not found").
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
	if !ok {
		return model.CommandResult{Success: false, ErrorMessage: "file_check needs params.paths: 1 to 10 paths"}
	}
	checkCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	results := collectors.CheckFiles(checkCtx, paths, local)
	return model.CommandResult{Success: true, Output: map[string]any{"files": results, "checked_at": time.Now().UTC().Format(time.RFC3339)}}
}

func busyFileCheck(cmd model.Command) model.CommandResult {
	paths, _ := fileCheckPaths(cmd.Params)
	files := make([]collectors.FileCheckResult, 0, len(paths))
	for _, p := range paths {
		files = append(files, collectors.FileCheckResult{Path: p, State: "unavailable", Reason: "another file check is running on this server"})
	}
	return model.CommandResult{Success: true, Output: map[string]any{"files": files, "checked_at": time.Now().UTC().Format(time.RFC3339)}}
}

func fileCheckPaths(params map[string]any) ([]string, bool) {
	raw, _ := params["paths"].([]any)
	if len(raw) == 0 || len(raw) > collectors.FileCheckMaxPaths {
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

func send(ctx context.Context, up commandResultSender, id string, result model.CommandResult, logf func(string, ...any)) {
	sendCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()
	if err := up.SendCommandResult(sendCtx, id, result); err != nil {
		logf("command result failed command_id=%s: %v", id, err)
	}
}
