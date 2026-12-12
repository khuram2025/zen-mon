package collectors

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"sync"
	"time"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/model"
)

const (
	execDefaultEvents = 500
	execMaxEvents     = 2000
	execDefaultBytes  = 512 * 1024
	execMaxBytes      = 2 * 1024 * 1024
	// Images are hashed when seen starting: one file at most this size, at
	// most execHashBudget bytes per collection, cached by path, size and
	// modification time.
	execHashMaxFile   = 256 * 1024 * 1024
	execHashBudget    = 128 * 1024 * 1024
	execHashCacheSize = 4096
	execIntervalS     = 10
)

// ProcessExecInterval is how often the record is read. The plan named a
// push subscription; the record reads by bookmark instead (Windows keeps
// every 4688/Sysmon 1 in the log, so completeness does not depend on the
// read rate; a log that wrapped between reads is reported as a gap).
const ProcessExecInterval = execIntervalS * time.Second

type execHashEntry struct {
	id   imageIdentity
	sum  string
	sig  string
	pub  string
	used time.Time
}

var execHashCache = struct {
	sync.Mutex
	by map[string]execHashEntry
}{by: map[string]execHashEntry{}}

// execImageFacts returns the image's SHA-256, its hash status and its
// Authenticode status. The file is opened only through openExecImage (local
// fixed volume, no reparse point on the path, verified final path) and read
// only through that handle. A cached result is used only for the same file
// identity (volume, file ID, size, write and change time, USN), and a result
// is kept only when the identity is unchanged after reading; useCache false
// (an on-demand assessment) always reads the file. Hash status: ok,
// unavailable (gone, unreadable or changed while read: "hash unavailable",
// never blank), not_local, not_a_file, too_large, budget (left for a later
// sighting), or skipped (Sysmon supplied the hash).
func execImageFacts(path string, wantHash, useCache bool, budget *int64) (sum, hashStatus, signature string) {
	sum, hashStatus, signature, _ = execImageDetails(path, wantHash, useCache, budget)
	return sum, hashStatus, signature
}

// execImageDetails is execImageFacts plus the signer of an embedded
// signature (execPublisher, read from the same handle; "" unless the status
// is "signed"), cached with the hash for the same file identity.
func execImageDetails(path string, wantHash, useCache bool, budget *int64) (sum, hashStatus, signature, publisher string) {
	skipped := func(st string) string {
		if wantHash {
			return st
		}
		return "skipped"
	}
	f, refused := openExecImage(path)
	if refused == imageNotFound || refused == imageDenied {
		refused = "unavailable"
	}
	if refused != "" {
		return "", skipped(refused), refused, ""
	}
	defer f.Close()
	before, err := identityOf(f)
	if err != nil {
		return "", skipped("unavailable"), "unavailable", ""
	}
	key := strings.ToLower(path)
	if useCache {
		execHashCache.Lock()
		if e, ok := execHashCache.by[key]; ok && e.id == before {
			e.used = execNow()
			execHashCache.by[key] = e
			execHashCache.Unlock()
			return e.sum, skipped("ok"), e.sig, e.pub
		}
		execHashCache.Unlock()
	}
	if before.size > execHashMaxFile {
		return "", skipped("too_large"), "too_large", ""
	}
	if *budget < before.size {
		return "", skipped("budget"), "budget", ""
	}
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, execHashMaxFile+1))
	*budget -= n
	if err != nil || n != before.size {
		return "", skipped("unavailable"), "unavailable", ""
	}
	sum = hex.EncodeToString(h.Sum(nil))
	signature = execSignature(f)
	if signature == "signed" {
		publisher = execPublisher(f)
	}
	if after, err := identityOf(f); err != nil || after != before {
		// Written while it was read: neither the hash nor the signature
		// describes one version of the file.
		return "", skipped("unavailable"), "unavailable", ""
	}
	execHashCache.Lock()
	if len(execHashCache.by) >= execHashCacheSize {
		var oldest string
		var at time.Time
		for k, e := range execHashCache.by {
			if oldest == "" || e.used.Before(at) {
				oldest, at = k, e.used
			}
		}
		delete(execHashCache.by, oldest)
	}
	execHashCache.by[key] = execHashEntry{id: before, sum: sum, sig: signature, pub: publisher, used: execNow()}
	execHashCache.Unlock()
	return sum, skipped("ok"), signature, publisher
}

func isExecKey(key string) bool { return strings.HasPrefix(key, execKeyPrefix) }

// CollectProcessExec reads the execution record once. Its bookmarks live in
// the record's own spool (separate from the main queue), so the cursors in
// and out are the record's only; a source no longer configured is dropped
// (re-enabling starts with the five-minute look-back, never replays).
func CollectProcessExec(ctx context.Context, cfg config.ProcessExecConfig, cursors map[string]string) Result {
	return CollectProcessExecWithin(ctx, cfg, cursors, 0)
}

// CollectProcessExecWithin bounds the whole batch, envelope included, to the
// smaller of the policy's max_bytes and payloadLimit (the agent's own upload
// limit; 0 = none).
func CollectProcessExecWithin(ctx context.Context, cfg config.ProcessExecConfig, cursors map[string]string, payloadLimit int) Result {
	r := Result{Metrics: []model.Metric{}, Inventory: map[string]any{}, Errors: map[string]string{}}
	started := time.Now()
	before := cloneStringMap(r.Errors)
	collectProcessExec(ctx, cfg, cursors, payloadLimit, &r)
	recordRun("process_exec", started, time.Since(started), newErrors(before, r.Errors))
	return r
}

// execEnvelopeReserve is kept free of records in every batch: the envelope
// (identifiers, config hash, version, times), the status block (two sources,
// errors cut to 256 bytes) and the health errors. Each record also counts
// the comma that separates it from the next.
const execEnvelopeReserve = 16 * 1024

type execMark struct{ key, bookmark string }

// ExecBatchBytes is the record budget of one batch: the smaller of the
// policy's max_bytes and payloadLimit, less the envelope reserve.
func ExecBatchBytes(cfg config.ProcessExecConfig, payloadLimit int) int {
	return max(ExecPayloadLimit(cfg, payloadLimit)-execEnvelopeReserve, 4096)
}

// ExecPayloadLimit is the most one marshalled batch may be: the smaller of
// the policy's max_bytes (bounded) and the agent's payload limit.
func ExecPayloadLimit(cfg config.ProcessExecConfig, payloadLimit int) int {
	limit := bounded(cfg.MaxBytes, execDefaultBytes, execMaxBytes)
	if payloadLimit > 0 && payloadLimit < limit {
		limit = payloadLimit
	}
	return limit
}

// TrimProcessExec keeps the first n records and moves each source's bookmark
// back to the last record kept (the cut records are read again next time;
// nothing is skipped). Used when a marshalled batch still exceeds a limit.
func (r *Result) TrimProcessExec(n int) {
	if n < 0 || n >= len(r.Metrics) {
		return
	}
	cursors := cloneStringMap(r.execStart)
	if len(r.execMarks) == len(r.Metrics) {
		for _, m := range r.execMarks[:n] {
			cursors[m.key] = m.bookmark
		}
		r.execMarks = r.execMarks[:n]
	} else {
		// No bookmark per record: keep every source at its previous bookmark
		// (the kept records are read again later and replaced by event_uid).
		r.execMarks = nil
	}
	r.Metrics, r.EventCursors = r.Metrics[:n], cursors
	if block, ok := r.Inventory["process_execution"].(map[string]any); ok {
		block["events"], block["trimmed"] = n, true
	}
}

func collectProcessExec(ctx context.Context, cfg config.ProcessExecConfig, cursors map[string]string, payloadLimit int, r *Result) {
	r.EventCursors = map[string]string{}
	r.execStart = map[string]string{}
	queries := execQueries(cfg)
	for _, q := range queries {
		if old := cursors[q.Key]; old != "" {
			r.execStart[q.Key] = old
		}
	}
	maxEvents := bounded(cfg.MaxEvents, execDefaultEvents, execMaxEvents)
	maxBytes := ExecBatchBytes(cfg, payloadLimit)
	mode := execCommandLineMode(cfg)
	hashBudget := int64(execHashBudget)
	remaining, used := maxEvents, 0
	seen := map[string]bool{}
	statuses := []map[string]any{}
	for i, q := range queries {
		if old := cursors[q.Key]; old != "" {
			r.EventCursors[q.Key] = old
		}
		status := map[string]any{"source": q.Source, "channel": q.Channel, "state": "ok", "collected": 0, "backlog": false, "gap": false}
		if remaining <= 0 || used >= maxBytes {
			status["backlog"] = true
			statuses = append(statuses, status)
			continue
		}
		quota := max(1, remaining/max(1, len(queries)-i))
		read, err := readDetailedEvents(ctx, q, cursors[q.Key], quota, 256)
		status["backlog"], status["gap"] = read.More, read.Gap
		if read.Gap && err == nil && len(read.Events) == 0 {
			delete(r.EventCursors, q.Key)
		}
		if err != nil {
			if errors.Is(err, ErrChannelNotFound) && q.Source == execSourceSysmon {
				// Sysmon is optional: its absence is a state, not a failure.
				status["state"] = "absent"
			} else {
				status["state"] = "error"
				status["error"] = truncateUTF8(err.Error(), 256)
				r.Errors["process_exec:"+q.Source] = truncateUTF8(err.Error(), 256)
			}
		}
		accepted, undecodable := 0, 0
		for _, ev := range read.Events {
			rec, derr := decodeExecEvent(ev.Raw, mode)
			if derr != nil {
				undecodable++
				r.EventCursors[q.Key] = ev.Bookmark
				continue
			}
			uid, _ := rec["event_uid"].(string)
			if seen[uid] {
				r.EventCursors[q.Key] = ev.Bookmark
				continue
			}
			if rec["action"] == "start" {
				if cfg.Hash {
					image, _ := rec["image"].(string)
					fromSysmon := rec["hash_status"] != nil
					sum, st, sig, pub := execImageDetails(image, !fromSysmon, true, &hashBudget)
					rec["signature"] = sig
					if pub != "" {
						// The signer of a valid embedded signature: what a
						// rule's trusted publishers compare with.
						rec["publisher"] = truncateUTF8(pub, 256)
					}
					if !fromSysmon {
						rec["hash_status"] = st
						if sum != "" {
							rec["sha256"], rec["hash_source"] = sum, "agent"
						}
					}
				} else if rec["hash_status"] == nil {
					rec["hash_status"], rec["signature"] = "disabled", "disabled"
				}
			}
			metric := model.Metric{Kind: "process_exec", Timestamp: time.Now().UTC(), Data: rec}
			encoded, merr := json.Marshal(metric)
			if merr != nil {
				undecodable++
				r.EventCursors[q.Key] = ev.Bookmark
				continue
			}
			if used+len(encoded)+1 > maxBytes || remaining <= 0 {
				// Not taken: the bookmark stays on the last record accepted.
				status["backlog"] = true
				break
			}
			seen[uid] = true
			used += len(encoded) + 1
			remaining--
			accepted++
			r.Metrics = append(r.Metrics, metric)
			r.EventCursors[q.Key] = ev.Bookmark
			r.execMarks = append(r.execMarks, execMark{q.Key, ev.Bookmark})
			status["last_event_at"] = rec["event_time"]
		}
		status["collected"] = accepted
		if undecodable > 0 {
			status["undecodable"] = undecodable
		}
		statuses = append(statuses, status)
	}
	r.Inventory["process_execution"] = map[string]any{
		"sources": statuses, "events": maxEvents - remaining, "bytes": used, "max_events": maxEvents,
		"max_bytes": maxBytes, "command_line": mode, "hash": cfg.Hash, "exits": cfg.Exits,
		"interval_s": execIntervalS, "checked_at": time.Now().UTC().Format(time.RFC3339),
	}
}
