package agent

import (
	"context"
	"encoding/json"
	"sync/atomic"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/config"
	"zenplus-agent/internal/enroll"
	"zenplus-agent/internal/model"
	"zenplus-agent/internal/spool"
)

// The process execution record has its own durable queue (exec-spool.db),
// bounded separately from the main spool and drained by its own upload
// worker: a burst of process starts, or an appliance outage while the record
// is on, fills only this queue and never blocks metrics, services or event
// details. Its bookmarks are saved atomically with its batches, so nothing
// is read twice or skipped across restarts. When the queue is full the
// collection is not taken (the bookmark stays, nothing is lost from the log
// unless it wraps) and counted as a spool_full loss.
const execSpoolMaxBytes = 64 * 1024 * 1024

// execStoreRef lets the heartbeat count the record queue's losses.
var execStoreRef atomic.Pointer[spool.Store]

func runExecCollection(ctx context.Context, cfg config.Config, store *spool.Store, enrollment enroll.Result, logf func(string, ...any)) bool {
	if !cfg.Collectors.ProcessExec.Enabled || store == nil {
		return false
	}
	cursors, err := store.EventCursors()
	if err != nil {
		logf("execution record cursor state unavailable: %v", err)
		return false
	}
	timeout := config.Duration(cfg.CollectorTimeoutSeconds, 20*time.Second)
	collectCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	result := collectors.CollectProcessExec(collectCtx, cfg.Collectors.ProcessExec, cursors)
	if len(result.Metrics) == 0 && sameCursors(cursors, result.EventCursors) {
		return false
	}
	now := time.Now().UTC()
	seq := uint64(now.UnixNano())
	seqEnd := seq
	if len(result.Metrics) > 0 {
		seqEnd = seq + uint64(len(result.Metrics)) - 1
	}
	batch := model.Batch{
		AgentID:       enrollment.Identity.AgentID,
		ServerID:      enrollment.Identity.ServerID,
		BatchID:       randomUUID(),
		SequenceStart: seq,
		SequenceEnd:   seqEnd,
		ConfigHash:    config.Hash(cfg),
		AgentVersion:  model.AgentVersion,
		CollectedAt:   now,
		Metrics:       result.Metrics,
		Inventory:     result.Inventory,
		Events:        []model.EventSummary{},
		Health:        model.Health{Status: "ok", CollectorErrors: result.Errors},
	}
	if len(result.Errors) > 0 {
		batch.Health.Status = "degraded"
	}
	payload, err := json.Marshal(batch)
	if err != nil {
		logf("execution record marshal failed: %v", err)
		return false
	}
	if cfg.Limits.MaxPayloadBytes > 0 && len(payload) > cfg.Limits.MaxPayloadBytes {
		logf("execution record payload too large: %d bytes", len(payload))
		noteLoss(lossPayloadTooLarge, now)
		return false
	}
	if _, err := store.EnqueueWithEventCursors(batch.BatchID, payload, execSpoolMaxBytes, result.EventCursors); err != nil {
		logf("execution record queue full: %v", err)
		noteLoss(lossSpoolFull, now)
		return false
	}
	return true
}

func sameCursors(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if b[k] != v {
			return false
		}
	}
	return true
}
