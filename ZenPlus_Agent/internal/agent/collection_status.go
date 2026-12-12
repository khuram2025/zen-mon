package agent

import (
	"context"
	"sync"
	"time"

	"zenplus-agent/internal/collectors"
	"zenplus-agent/internal/model"
	"zenplus-agent/internal/spool"
)

// Loss kinds the agent counts itself; the spool counts pruned and quarantined batches.
const (
	lossPayloadTooLarge = "payload_too_large"
	lossSpoolFull       = "spool_full"
	lossPruned          = "pruned"
	lossQuarantined     = "quarantined"
)

// losses counts collections the agent dropped before they reached the spool.
// Before 1.15.0 each was only a line in the local log (D9).
var losses = struct {
	sync.Mutex
	since           time.Time
	payloadTooLarge uint64
	spoolFull       uint64
	lastAt          *time.Time
	last            string
	// What the spool had counted when last seen, to date its losses.
	pruned, quarantined uint64
}{since: time.Now().UTC()}

func noteLoss(kind string, now time.Time) {
	losses.Lock()
	defer losses.Unlock()
	switch kind {
	case lossPayloadTooLarge:
		losses.payloadTooLarge++
	case lossSpoolFull:
		losses.spoolFull++
	}
	at := now.UTC()
	losses.lastAt = &at
	losses.last = kind
}

// lossCounters combines the agent's and the spool's counts. A spool count
// that grew since the last look dates the loss now.
func lossCounters(store *spool.Store, now time.Time) model.LossCounters {
	var pruned, quarantined uint64
	if store != nil {
		pruned, quarantined = store.LossCounts()
	}
	if exec := execStoreRef.Load(); exec != nil && exec != store {
		p, q := exec.LossCounts()
		pruned, quarantined = pruned+p, quarantined+q
	}
	if fim := fimStoreRef.Load(); fim != nil && fim != store {
		p, q := fim.LossCounts()
		pruned, quarantined = pruned+p, quarantined+q
	}
	losses.Lock()
	defer losses.Unlock()
	if pruned > losses.pruned || quarantined > losses.quarantined {
		at := now.UTC()
		losses.lastAt = &at
		if quarantined > losses.quarantined {
			losses.last = lossQuarantined
		} else {
			losses.last = lossPruned
		}
	}
	losses.pruned, losses.quarantined = pruned, quarantined
	out := model.LossCounters{
		Since:           losses.since,
		PayloadTooLarge: losses.payloadTooLarge,
		SpoolFull:       losses.spoolFull,
		Pruned:          pruned,
		Quarantined:     quarantined,
		LastLoss:        losses.last,
	}
	if losses.lastAt != nil {
		at := *losses.lastAt
		out.LastLossAt = &at
	}
	return out
}

// collectionStatus is the heartbeat's Collection block (collection_status_v1).
func collectionStatus(ctx context.Context, store *spool.Store, now time.Time) *model.CollectionStatus {
	prereqs, timeSource, checkedAt := collectors.HostChecks(ctx, now)
	if prereqs == nil {
		prereqs = []model.Prerequisite{}
	}
	return &model.CollectionStatus{
		Collectors:      collectors.CollectorStatuses(),
		Losses:          lossCounters(store, now),
		MissingChannels: collectors.MissingChannels(),
		Prerequisites:   prereqs,
		TimeSource:      timeSource,
		CheckedAt:       checkedAt,
	}
}
