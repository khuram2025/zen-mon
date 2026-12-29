package main

import "testing"

func TestRoute(t *testing.T) {
	for mask, want := range []int{-1, 0, 1, -1} {
		if got := selectOwner(func(i int) bool { return mask&(1<<i) != 0 }); got != want {
			t.Fatalf("mask %d: %d", mask, got)
		}
	}
}

func TestEndpoints(t *testing.T) {
	c := config{Site: "01234567-0123-0123-0123-012345678901", Controllers: []string{"192.0.2.1", "192.0.2.2"}, Endpoints: []string{"192.0.2.3", "192.0.2.4"}}
	if !c.valid() {
		t.Fatal("valid route refused")
	}
	for _, addr := range []string{"192.0.2.1", "127.0.0.1", "0.0.0.0", "::1", "router.example", "192.0.2.3:443"} {
		c.Endpoints[1] = addr
		if c.valid() {
			t.Fatal("invalid endpoint accepted")
		}
	}
}
