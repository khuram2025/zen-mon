package collectors

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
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
	execIntervalS     = 30
)

// ProcessExecInterval is how often the record is read (seconds).
const ProcessExecInterval = execIntervalS

type execHashEntry struct {
	size  int64
	mtime time.Time
	sum   string
	used  time.Time
}

var execHashCache = struct {
	sync.Mutex
	by map[string]execHashEntry
}{by: map[string]execHashEntry{}}

// execHashImage returns the image's SHA-256 and its status: ok, unavailable
// (gone or unreadable: "hash unavailable", never blank), too_large, budget
// (left for a later sighting), or not_a_file.
func execHashImage(path string, budget *int64) (string, string) {
	if path == "" {
		return "", "unavailable"
	}
	info, err := os.Stat(path)
	if err != nil {
		return "", "unavailable"
	}
	if !info.Mode().IsRegular() {
		return "", "not_a_file"
	}
	key := strings.ToLower(path)
	execHashCache.Lock()
	if e, ok := execHashCache.by[key]; ok && e.size == info.Size() && e.mtime.Equal(info.ModTime()) {
		e.used = execNow()
		execHashCache.by[key] = e
		execHashCache.Unlock()
		return e.sum, "ok"
	}
	execHashCache.Unlock()
	if info.Size() > execHashMaxFile {
		return "", "too_large"
	}
	if *budget < info.Size() {
		return "", "budget"
	}
	f, err := os.Open(path)
	if err != nil {
		return "", "unavailable"
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, io.LimitReader(f, execHashMaxFile+1))
	*budget -= n
	if err != nil || n != info.Size() {
		return "", "unavailable"
	}
	sum := hex.EncodeToString(h.Sum(nil))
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
	execHashCache.by[key] = execHashEntry{size: info.Size(), mtime: info.ModTime(), sum: sum, used: execNow()}
	execHashCache.Unlock()
	return sum, "ok"
}

func isExecKey(key string) bool { return strings.HasPrefix(key, execKeyPrefix) }

// reconcileExecCursors keeps the record's bookmarks next to those of the
// event filters. The event collector keeps only its own active keys, so the
// record's keys are put back while it is on and dropped once it is off (a
// re-enabled record starts with the five-minute look-back, never replays).
func reconcileExecCursors(enabled bool, cursors map[string]string, r *Result) {
	if r.EventCursors == nil {
		hasExec := false
		for k := range cursors {
			if isExecKey(k) {
				hasExec = true
				break
			}
		}
		if enabled || !hasExec {
			return
		}
		r.EventCursors = map[string]string{}
		for k, v := range cursors {
			if !isExecKey(k) {
				r.EventCursors[k] = v
			}
		}
		return
	}
	for k, v := range cursors {
		if isExecKey(k) {
			if enabled {
				if _, kept := r.EventCursors[k]; !kept {
					r.EventCursors[k] = v
				}
			} else {
				delete(r.EventCursors, k)
			}
		}
	}
}

func collectProcessExec(ctx context.Context, cfg config.ProcessExecConfig, cursors map[string]string, r *Result) {
	if r.EventCursors == nil {
		r.EventCursors = map[string]string{}
		for k, v := range cursors {
			if !isExecKey(k) {
				r.EventCursors[k] = v
			}
		}
	}
	queries := execQueries(cfg)
	active := map[string]bool{}
	for _, q := range queries {
		active[q.Key] = true
	}
	for k := range r.EventCursors {
		if isExecKey(k) && !active[k] {
			delete(r.EventCursors, k)
		}
	}
	maxEvents := bounded(cfg.MaxEvents, execDefaultEvents, execMaxEvents)
	maxBytes := bounded(cfg.MaxBytes, execDefaultBytes, execMaxBytes)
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
				r.Errors["process_exec:"+q.Source] = err.Error()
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
			if rec["action"] == "start" && rec["hash_status"] == nil {
				if cfg.Hash {
					image, _ := rec["image"].(string)
					sum, st := execHashImage(image, &hashBudget)
					rec["hash_status"] = st
					if sum != "" {
						rec["sha256"], rec["hash_source"] = sum, "agent"
					}
				} else {
					rec["hash_status"] = "disabled"
				}
			}
			metric := model.Metric{Kind: "process_exec", Timestamp: time.Now().UTC(), Data: rec}
			encoded, merr := json.Marshal(metric)
			if merr != nil {
				undecodable++
				r.EventCursors[q.Key] = ev.Bookmark
				continue
			}
			if used+len(encoded) > maxBytes || remaining <= 0 {
				status["backlog"] = true
				break
			}
			seen[uid] = true
			used += len(encoded)
			remaining--
			accepted++
			r.Metrics = append(r.Metrics, metric)
			r.EventCursors[q.Key] = ev.Bookmark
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
