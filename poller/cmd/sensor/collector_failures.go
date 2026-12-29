package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"sync"
	"syscall"
)

// Only fixed categories and numeric HTTP codes leave the worker. Never include
// request URLs, query strings, identifiers, payloads or raw transport errors.
type failureCounters struct {
	mu     sync.Mutex
	values map[string]uint64
}

func (w *worker) fail(cause string) {
	f := &w.failures
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.values == nil {
		f.values = make(map[string]uint64)
	}
	if _, known := f.values[cause]; !known && len(f.values) >= 63 {
		cause = "other"
	}
	f.values[cause]++
	n := f.values[cause]
	if n&(n-1) == 0 {
		log.Printf("collector role=%s cause=%s count=%d", w.role, cause, n)
	}
}

func (f *failureCounters) snapshot() (uint64, map[string]uint64) {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make(map[string]uint64, len(f.values))
	var total uint64
	for k, v := range f.values {
		out[k] = v
		total += v
	}
	return total, out
}

func failureKind(origin string, e error) string {
	var r *responseError
	var netErr net.Error
	switch {
	case errors.As(e, &r):
		return fmt.Sprintf("%s_http_%d", origin, r.statusCode)
	case errors.Is(e, syscall.ECONNREFUSED):
		return origin + "_refused"
	case errors.Is(e, context.DeadlineExceeded):
		return origin + "_timeout"
	case errors.As(e, &netErr):
		return origin + "_network"
	default:
		return origin + "_invalid"
	}
}
func relayKind(r *http.Request) string {
	if r != nil && r.URL != nil {
		switch r.URL.Path {
		case "/api/v1/agents/heartbeat":
			return "heartbeat"
		case "/api/v1/agents/commands/poll":
			return "commands"
		case "/api/v1/agents/results/host":
			return "results"
		case "/api/v1/agents/config":
			return "config"
		case "/api/v1/agents/packages/manifest":
			return "manifest"
		case "/api/v1/agents/packages/linux/latest":
			return "linux_latest"
		case "/api/v1/agents/packages/windows/latest":
			return "windows_latest"
		case "/api/v1/agents/apm/enroll":
			return "apm_enroll"
		case "/api/v1/agents/apm/discovery":
			return "apm_discovery"
		}
	}
	return "relay"
}
