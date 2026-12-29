package main

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/google/uuid"
)

type roleGrant struct {
	Sensor, Site, Role, Scope          string
	Active, Legacy, Paired, Replay     bool
	Revision, Epoch, Interval, Expires int64
	Addresses                          []string
}
type stats struct {
	Version     string            `json:"version"`
	Queued      int64             `json:"queued"`
	Quarantined int64             `json:"quarantined"`
	Replay      bool              `json:"replay_capable"`
	Errors      uint64            `json:"errors"`
	Dropped     uint64            `json:"dropped"`
	KernelDrops uint64            `json:"kernel_drops"`
	Accepted    uint64            `json:"accepted"`
	Oldest      int64             `json:"oldest_s"`
	Causes      map[string]uint64 `json:"error_causes,omitempty"`
	Retries     uint64            `json:"lease_retries,omitempty"`
}
type observation struct {
	Source string         `json:"source"`
	At     int64          `json:"at"`
	Data   map[string]any `json:"data"`
}
type block struct {
	Site     string        `json:"site"`
	ID       string        `json:"id"`
	Epoch    int64         `json:"epoch"`
	Observed int64         `json:"observed"`
	Records  []observation `json:"records"`
	Scope    string        `json:"scope,omitempty"`
}
type worker struct {
	c                       *client
	role, dir               string
	cipher                  cipher.AEAD
	maxBytes                int64
	failures                failureCounters
	leaseRetries            atomic.Uint64
	loss, sent, kernelDrops atomic.Uint64
	bytes, oldest, held     atomic.Int64
	records                 chan observation
	allowed                 map[string]bool
	grant                   roleGrant
}

func (w *worker) report() stats {
	var age int64
	if oldest := w.oldest.Load(); oldest != 0 {
		age = max(0, time.Now().Unix()-oldest)
	}
	held := w.held.Load()
	total, causes := w.failures.snapshot()
	return stats{sensorVersion(), max(0, w.bytes.Load()-held), held, true, total, w.loss.Load(), w.kernelDrops.Load(), w.sent.Load(), age, causes, w.leaseRetries.Load()}
}
func (w *worker) emit(source string, data map[string]any) {
	item := observation{source, time.Now().Unix(), data}
	select {
	case w.records <- item:
		return
	default:
	}
	// Poll workers can safely wait for the durable writer. UDP readers cannot:
	// blocking their receive path would move loss into the kernel's socket queue.
	if w.role == "interfaces" || w.role == "discovery" {
		timer := time.NewTimer(5 * time.Second)
		defer timer.Stop()
		select {
		case w.records <- item:
			return
		case <-timer.C:
		}
	}
	w.loss.Add(1)
}
func (w *worker) authorize(ctx context.Context) (roleGrant, error) {
	var signed struct {
		Payload []byte
		MAC     string
	}
	var grant roleGrant
	req, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	err := w.c.doJSON(req, http.MethodPost, "/api/v1/sensor/collector/"+w.role+"/lease", w.report(), &signed, "")
	if err != nil {
		return grant, err
	}
	mac := hmac.New(sha256.New, []byte(w.c.state.APIKey))
	mac.Write([]byte("collector-v1:"))
	mac.Write(signed.Payload)
	sig, err := hex.DecodeString(signed.MAC)
	if err != nil || !hmac.Equal(sig, mac.Sum(nil)) {
		return grant, errors.New("untrusted grant")
	}
	now := time.Now().Unix()
	if json.Unmarshal(signed.Payload, &grant) != nil || grant.Role != w.role || grant.Sensor != w.c.state.SensorID || grant.Expires <= now || grant.Expires > now+65 || grant.Interval < 30 || len(grant.Addresses) > 1000 {
		return roleGrant{}, errors.New("invalid grant")
	}
	if _, err = uuid.Parse(grant.Site); err != nil {
		return roleGrant{}, errors.New("invalid site")
	}
	if grant.Replay && (grant.Active || !grant.Paired || grant.Epoch != 0 || !replayRole(w.role)) {
		return roleGrant{}, errors.New("invalid replay grant")
	}
	return grant, nil
}

// Only a transient lease service refusal is retried. The original lookup
// budget and active grant deadline apply to both attempts.
func (w *worker) renew(ctx context.Context, expires int64) (roleGrant, error) {
	deadline := time.Now().Add(8 * time.Second)
	if expires > 0 && time.Unix(expires, 0).Before(deadline) {
		deadline = time.Unix(expires, 0)
	}
	lookup, finish := context.WithDeadline(ctx, deadline)
	defer finish()
	grant, err := w.authorize(lookup)
	var r *responseError
	if !errors.As(err, &r) || r.statusCode != http.StatusServiceUnavailable {
		return grant, err
	}
	delay := max(350*time.Millisecond, r.retryAfter)
	if time.Until(deadline) <= delay+500*time.Millisecond {
		return grant, err
	}
	select {
	case <-lookup.Done():
		return roleGrant{}, lookup.Err()
	case <-time.After(delay):
		w.leaseRetries.Add(1)
		return w.authorize(lookup)
	}
}

func replayRole(role string) bool {
	switch role {
	case "interfaces", "discovery", "traps", "sflow", "netflow", "syslog":
		return true
	}
	return false
}

func runRole(cfg *runtimeConfig, c *client, role string) error {
	switch role {
	case "interfaces", "discovery", "netflow", "sflow", "traps", "syslog", "agents", "apm", "ncm":
	default:
		return errors.New("unknown collector role")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer cancel()
	c.httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	w := &worker{role: role, c: c, maxBytes: cfg.spoolMaxBytes}
	if w.maxBytes < 1048576 {
		return errors.New("spool capacity too small")
	}
	var stop context.CancelFunc
	var done chan error
	var until int64
	tick := time.NewTicker(10 * time.Second)
	defer tick.Stop()
	shutdown := func() {
		if stop != nil {
			stop()
			<-done
			stop = nil
			done = nil
		}
	}
	defer shutdown()
	running, _ := os.Stat("/proc/self/exe")
	for {
		// The main sensor installs its update atomically. Let systemd reopen the new binary.
		if next, e := os.Stat(os.Args[0]); e == nil && running != nil && !os.SameFile(running, next) {
			return nil
		}
		if stop != nil && time.Now().Unix() >= until {
			shutdown()
		}
		var expires int64
		if stop != nil {
			expires = until
		}
		grant, err := w.renew(ctx, expires)
		// A slow renewal must never keep a previous owner running past expiry.
		if stop != nil && time.Now().Unix() >= until {
			shutdown()
		}
		if err != nil {
			if ctx.Err() != nil && errors.Is(err, context.Canceled) {
				return nil
			}
			w.fail(failureKind("lease", err))
			var r *responseError
			if time.Now().Unix() >= until || (errors.As(err, &r) && r.statusCode >= 400 && r.statusCode < 500 && r.statusCode != 429) {
				shutdown()
			}
		} else {
			same := grant.Site == w.grant.Site && grant.Revision == w.grant.Revision && grant.Epoch == w.grant.Epoch && strings.Join(grant.Addresses, ",") == strings.Join(w.grant.Addresses, ",")
			if (!grant.Active && !grant.Replay) || !same || grant.Replay != w.grant.Replay {
				shutdown()
			}
			if grant.Active || grant.Replay {
				until = grant.Expires
				if !grant.Paired {
					until += 72*3600 - 35
				}
				if stop == nil {
					w.grant = grant
					w.allowed = map[string]bool{}
					for _, ip := range grant.Addresses {
						if a, e := netip.ParseAddr(ip); e == nil {
							w.allowed[a.Unmap().String()] = true
						}
					}
					w.dir = filepath.Join(cfg.stateDir, "collector", grant.Site, grant.Sensor, role)
					if e := os.MkdirAll(w.dir, 0700); e != nil {
						return e
					}
					mac := hmac.New(sha256.New, []byte(c.state.APIKey))
					mac.Write([]byte("site-spool-v1:" + grant.Site + ":" + role))
					key, _ := aes.NewCipher(mac.Sum(nil))
					w.cipher, _ = cipher.NewGCM(key)
					depth := 8192
					switch role {
					case "netflow", "sflow":
						depth = 65536
					case "syslog":
						depth = 32768
					}
					w.records = make(chan observation, depth)
					stop, done = w.launch(ctx)
				}
			}
		}
		var expiry <-chan time.Time
		if stop != nil {
			expiry = time.After(time.Until(time.Unix(until, 0)))
		}
		select {
		case <-ctx.Done():
			return nil
		case <-expiry:
			shutdown()
		case e := <-done:
			stop()
			stop = nil
			done = nil
			if e != nil {
				return e
			}
		case <-tick.C:
		}
	}
}
func (w *worker) launch(parent context.Context) (context.CancelFunc, chan error) {
	child, cancel := context.WithCancel(parent)
	result := make(chan error, 1)
	go func() { result <- w.collect(child) }()
	return cancel, result
}
func (w *worker) collect(ctx context.Context) error {
	if w.grant.Replay {
		// A standby can flush its old files but cannot start polling or listen.
		w.measureSpool()
		w.drain(ctx)
		return nil
	}
	writeCtx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); w.queue(writeCtx) }()
	defer func() { cancel(); <-done }()
	switch w.role {
	case "discovery", "interfaces":
		return w.poll(ctx)
	case "agents", "apm":
		return w.relay(ctx)
	case "ncm":
		return w.backup(ctx)
	default:
		return w.listen(ctx)
	}
}
func (w *worker) seal(b block) ([]byte, error) {
	raw, err := json.Marshal(b)
	if err != nil {
		return nil, err
	}
	n := make([]byte, w.cipher.NonceSize())
	if _, err = rand.Read(n); err != nil {
		return nil, err
	}
	return w.cipher.Seal(n, n, raw, []byte(w.role)), nil
}
func (w *worker) open(buf []byte) (block, error) {
	var b block
	n := w.cipher.NonceSize()
	if len(buf) < n {
		return b, errors.New("short batch")
	}
	raw, err := w.cipher.Open(nil, buf[:n], buf[n:], []byte(w.role))
	if err != nil {
		return b, err
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber() // Preserve unsigned 64-bit counters through encrypted replay.
	err = decoder.Decode(&b)
	if err != nil || b.Site != w.grant.Site || len(b.Records) == 0 {
		return block{}, errors.New("invalid queued record")
	}
	return b, nil
}
func (w *worker) store(items []observation) error {
	b := block{w.grant.Site, uuid.NewString(), w.grant.Epoch, items[0].At, items, w.grant.Scope}
	buf, err := w.seal(b)
	if err != nil {
		return err
	}
	if w.bytes.Load()+int64(len(buf)) > w.maxBytes {
		return errors.New("queue limit")
	}
	path := filepath.Join(w.dir, fmt.Sprintf("%020d-%s.batch", time.Now().UnixNano(), b.ID))
	f, err := os.OpenFile(path+".part", os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	defer os.Remove(path + ".part")
	if _, err = f.Write(buf); err == nil {
		err = f.Sync()
	}
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	if err = os.Rename(path+".part", path); err != nil {
		return err
	}
	w.bytes.Add(int64(len(buf)))
	return syncStateDirectory(w.dir)
}
func (w *worker) measureSpool() {
	paths, _ := filepath.Glob(filepath.Join(w.dir, "*.batch*"))
	var size, held int64
	for _, p := range paths {
		if s, e := os.Stat(p); e == nil {
			size += s.Size()
			if !strings.HasSuffix(p, ".batch") {
				held += s.Size()
			}
		}
	}
	w.bytes.Store(size)
	w.held.Store(held)
}

func (w *worker) queue(ctx context.Context) {
	w.measureSpool()
	done := make(chan struct{})
	go func() { defer close(done); w.drain(ctx) }()
	timer := time.NewTicker(time.Second)
	defer timer.Stop()
	target := 1024
	budget := 700000
	if w.role == "netflow" || w.role == "sflow" || w.role == "syslog" {
		target = 4096
		budget = 1350000
	}
	items := make([]observation, 0, target)
	used := 0
	flush := func() {
		if len(items) > 0 {
			if err := w.store(items); err != nil {
				w.loss.Add(uint64(len(items)))
				w.fail("spool_store")
			}
			items = items[:0]
			used = 0
		}
	}
	appendOne := func(v observation) {
		data, err := json.Marshal(v)
		if err != nil || len(data) > 65536 {
			w.loss.Add(1)
			return
		}
		if used+len(data) > budget || len(items) >= target {
			flush()
		}
		items = append(items, v)
		used += len(data)
	}
	for {
		select {
		case <-ctx.Done():
			for n := len(w.records); n > 0; n-- {
				appendOne(<-w.records)
			}
			flush()
			<-done
			return
		case v := <-w.records:
			appendOne(v)
		case <-timer.C:
			flush()
		}
	}
}
func (w *worker) drain(ctx context.Context) {
	delay := time.Second
	for ctx.Err() == nil {
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		paths, _ := filepath.Glob(filepath.Join(w.dir, "*.batch"))
		sort.Strings(paths)
		if len(paths) == 0 {
			w.oldest.Store(0)
		}
		delay = time.Second
		if len(paths) > 0 {
			delay = 40 * time.Millisecond
		}
		for _, path := range paths {
			if ctx.Err() != nil {
				return
			}
			raw, err := os.ReadFile(path)
			if err != nil {
				w.fail("spool_read")
				break
			}
			b, e := w.open(raw)
			if e != nil {
				w.fail("spool_decode")
				if os.Rename(path, path+".corrupt") == nil {
					w.held.Add(int64(len(raw)))
					w.loss.Add(1)
				}
				continue
			}
			w.oldest.Store(b.Observed)
			rejected := b.Scope != w.grant.Scope
			for _, item := range b.Records {
				if !w.allowed[item.Source] {
					rejected = true
					break
				}
			}
			if rejected {
				if os.Rename(path, path+".rejected") == nil {
					w.held.Add(int64(len(raw)))
					w.loss.Add(uint64(len(b.Records)))
				}
				continue
			}
			if time.Now().Unix()-b.Observed >= 72*3600 {
				w.loss.Add(uint64(len(b.Records)))
			} else {
				if !w.grant.Replay {
					b.Epoch = w.grant.Epoch
				}
				var ack struct{ Accepted int }
				err = w.c.doJSON(ctx, http.MethodPost, "/api/v1/sensor/collector/"+w.role+"/results", b, &ack, "")
				if err != nil || ack.Accepted != len(b.Records) {
					var resp *responseError
					if ctx.Err() != nil && errors.Is(err, context.Canceled) {
						// Shutdown leaves the unacknowledged file for replay.
						return
					}
					w.fail(failureKind("upload", err))
					if errors.As(err, &resp) && (resp.statusCode == 422 || resp.statusCode == 413) {
						if os.Rename(path, path+".rejected") == nil {
							w.held.Add(int64(len(raw)))
							w.loss.Add(uint64(len(b.Records)))
						}
						continue
					}
					delay = 5 * time.Second
					break
				}
				w.sent.Add(uint64(len(b.Records)))
			}
			if os.Remove(path) == nil {
				w.bytes.Add(-int64(len(raw)))
			}
		}
	}
}
