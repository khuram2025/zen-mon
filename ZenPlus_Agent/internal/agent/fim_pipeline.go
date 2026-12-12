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

// File integrity (docs/file-integrity.md) has its own durable queue
// (fim-spool.db) and upload worker, like the execution record, and keeps its
// baseline in that queue: a cycle's baseline change is written in the same
// transaction as the batch that reports it, so each change is reported once.
// A full queue refuses both, the paths stay dirty and are compared again.
const (
	fimSpoolMaxBytes = 64 * 1024 * 1024
	fimHealthEvery   = 5 * time.Minute
	// fimEventBytes is a generous size of one file event (two hashes, two paths).
	fimEventBytes = 2048
)

var fimStoreRef atomic.Pointer[spool.Store]

type fimPipeline struct {
	engine   *collectors.FimEngine
	store    *spool.Store
	active   bool
	healthAt time.Time
}

func newFimPipeline(store *spool.Store, logf func(string, ...any)) *fimPipeline {
	p := &fimPipeline{store: store, engine: collectors.NewFimEngine(nil, nil, nil)}
	if store == nil {
		return p
	}
	entries, err := store.StateEntries(collectors.FimStateBucket)
	if err != nil {
		logf("file integrity baseline unavailable: %v", err)
	}
	p.engine.Load(entries)
	return p
}

func (p *fimPipeline) Close() { p.engine.Close() }

// run compares once. true: a batch was queued.
func (p *fimPipeline) run(ctx context.Context, cfg config.Config, enrollment enroll.Result, logf func(string, ...any)) bool {
	if p.store == nil || ctx.Err() != nil {
		return false
	}
	fim := cfg.Collectors.FileIntegrity
	if !fim.Enabled {
		if p.active {
			// Turned off: stop watching and forget the baseline, so turning it on
			// again records a new baseline instead of reporting what changed meanwhile.
			p.engine.Close()
			if err := p.store.ApplyState(spool.StateChange{Bucket: collectors.FimStateBucket, Reset: true}); err != nil {
				logf("file integrity baseline not cleared: %v", err)
			}
			p.engine = collectors.NewFimEngine(nil, nil, nil)
			p.engine.Load(nil)
			p.active = false
		}
		return false
	}
	p.active = true
	limit := cfg.Limits.MaxPayloadBytes
	if limit <= 0 {
		limit = 2 << 20
	}
	p.engine.MaxEvents = max(50, min(collectors.FimMaxEventsPerBatch, (limit-32*1024)/fimEventBytes))
	now := time.Now().UTC()
	cycle := p.engine.Cycle(fim, cfg.FileCheck, now)
	if len(cycle.Events) == 0 && len(cycle.Change) == 0 && now.Sub(p.healthAt) < fimHealthEvery {
		return false
	}
	payload, batchID, err := fimPayload(cfg, enrollment, cycle, now)
	if err == nil && len(payload) > limit {
		err = errTooLarge
	}
	if err != nil {
		logf("file integrity batch not built: %v", err)
		p.engine.Discard(cycle)
		p.engine.MaxEvents = max(10, p.engine.MaxEvents/2)
		noteLoss(lossPayloadTooLarge, now)
		return false
	}
	change := spool.StateChange{Bucket: collectors.FimStateBucket, Put: map[string][]byte{}}
	for k, v := range cycle.Change {
		if v == nil {
			change.Delete = append(change.Delete, k)
		} else {
			change.Put[k] = v
		}
	}
	if _, err := p.store.EnqueueWithState(batchID, payload, fimSpoolMaxBytes, change); err != nil {
		logf("file integrity queue full: %v", err)
		p.engine.Discard(cycle)
		noteLoss(lossSpoolFull, now)
		return false
	}
	cycle.Commit()
	p.healthAt = now
	return true
}

type tooLarge struct{}

func (tooLarge) Error() string { return "the batch is over the payload limit" }

var errTooLarge error = tooLarge{}

func fimPayload(cfg config.Config, enrollment enroll.Result, cycle *collectors.FimCycle, now time.Time) ([]byte, string, error) {
	seq := uint64(now.UnixNano())
	seqEnd := seq
	if n := len(cycle.Events); n > 0 {
		seqEnd = seq + uint64(n) - 1
	}
	metrics := cycle.Events
	if metrics == nil {
		metrics = []model.Metric{}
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
		Metrics:       metrics,
		Inventory:     map[string]any{"file_integrity": cycle.Status},
		Events:        []model.EventSummary{},
		Health:        model.Health{Status: "ok", CollectorErrors: map[string]string{}},
	}
	payload, err := json.Marshal(batch)
	return payload, batch.BatchID, err
}
