package agent

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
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
	result := collectors.CollectProcessExecWithin(collectCtx, cfg.Collectors.ProcessExec, cursors, cfg.Limits.MaxPayloadBytes)
	now := time.Now().UTC()
	health := execHealthKey(result.Inventory)
	if len(result.Metrics) == 0 && sameCursors(cursors, result.EventCursors) && !execHealth.due(health, now) {
		return false
	}
	payload, batchID, err := execPayload(cfg, enrollment, &result, now)
	if err != nil {
		logf("execution record batch not built: %v", err)
		noteLoss(lossPayloadTooLarge, now)
		return false
	}
	if _, err := store.EnqueueWithEventCursors(batchID, payload, execSpoolMaxBytes, result.EventCursors); err != nil {
		logf("execution record queue full: %v", err)
		noteLoss(lossSpoolFull, now)
		return false
	}
	execHealth.sent(health, now)
	return true
}

// execPayload marshals the batch within the smaller of the policy's
// max_bytes and the agent's payload limit. The collector already budgets the
// envelope; should the batch still be over, it is cut back to a record
// boundary (bookmarks move back with it, so the cut records are read again
// next time) instead of being refused and retried unchanged.
func execPayload(cfg config.Config, enrollment enroll.Result, result *collectors.Result, now time.Time) ([]byte, string, error) {
	limit := collectors.ExecPayloadLimit(cfg.Collectors.ProcessExec, cfg.Limits.MaxPayloadBytes)
	for {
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
			return nil, "", err
		}
		if len(payload) <= limit {
			return payload, batch.BatchID, nil
		}
		if len(result.Metrics) == 0 {
			return nil, "", fmt.Errorf("status block alone is %d bytes, over %d", len(payload), limit)
		}
		result.TrimProcessExec(len(result.Metrics) * limit / len(payload))
	}
}

// Source health (which sources answer, read errors, a wrapped log) reaches
// the appliance even while no process starts: a batch with only the status
// block is queued when the health changed, or every execHealthEvery.
const execHealthEvery = 5 * time.Minute

type execHealthMemo struct {
	mu  sync.Mutex
	key string
	at  time.Time
}

var execHealth execHealthMemo

func (m *execHealthMemo) due(key string, now time.Time) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return key != m.key || now.Sub(m.at) >= execHealthEvery
}

func (m *execHealthMemo) sent(key string, now time.Time) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.key, m.at = key, now
}

// execHealthKey is the status block without its counters and times: what
// changes when a source starts or stops answering.
func execHealthKey(inventory map[string]any) string {
	block, _ := inventory["process_execution"].(map[string]any)
	sources, _ := block["sources"].([]map[string]any)
	parts := []string{fmt.Sprint(block["command_line"], block["hash"], block["exits"])}
	for _, s := range sources {
		parts = append(parts, fmt.Sprint(s["source"], s["state"], s["error"], s["gap"]))
	}
	return strings.Join(parts, "|")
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
