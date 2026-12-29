package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestWorkerFailureBoundaries(t *testing.T) {
	var w worker
	var wg sync.WaitGroup
	for i := 0; i < 100; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			w.fail(failureKind("lease", &responseError{statusCode: 400 + i, body: "sensitive test text"}))
			_ = w.report()
		}(i)
	}
	wg.Wait()
	r := w.report()
	if r.Errors != 100 || len(r.Causes) != 64 || r.Causes["other"] != 37 {
		t.Fatal(r)
	}
	r.Causes["other"] = 0
	if w.report().Causes["other"] != 37 {
		t.Fatal("aliased report")
	}
	if failureKind("lease", context.DeadlineExceeded) != "lease_timeout" {
		t.Fatal("incorrect category")
	}
}
func TestBoundedRenewal(t *testing.T) {
	for _, tt := range []struct {
		code, want int
		after      string
	}{{503, 2, ""}, {503, 1, "60"}, {401, 1, ""}, {429, 1, ""}, {500, 1, ""}} {
		var count atomic.Int32
		srv := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			count.Add(1)
			if tt.after != "" {
				rw.Header().Set("Retry-After", tt.after)
			}
			rw.WriteHeader(tt.code)
		}))
		w := worker{role: "agents", c: &client{baseURL: srv.URL, httpClient: srv.Client(), state: &state{}}}
		_, err := w.renew(context.Background(), 0)
		var resp *responseError
		if !errors.As(err, &resp) || resp.statusCode != tt.code || int(count.Load()) != tt.want || w.report().Retries != uint64(tt.want-1) {
			t.Fatal(tt, err, count.Load())
		}
		_, err = w.renew(context.Background(), time.Now().Unix()-1)
		if !errors.Is(err, context.DeadlineExceeded) || int(count.Load()) != tt.want {
			t.Fatal("expired lease", err)
		}
		srv.Close()
	}
}
