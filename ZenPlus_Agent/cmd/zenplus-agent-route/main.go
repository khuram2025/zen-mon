// Command zenplus-agent-route forwards opaque TLS connections from an agent
// to its current collector. It never stores agent secrets or replays requests.
package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"regexp"
	"time"
)

type config struct {
	Site                   string
	Controllers, Endpoints []string
	CA                     string
}

func (c config) valid() bool {
	if !regexp.MustCompile("^[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$").MatchString(c.Site) || len(c.Controllers) != 2 || len(c.Endpoints) != 2 {
		return false
	}
	seen := map[netip.Addr]bool{}
	for _, s := range append(append([]string{}, c.Controllers...), c.Endpoints...) {
		a, err := netip.ParseAddr(s)
		if err != nil || !a.Is4() || !a.IsGlobalUnicast() || seen[a] {
			return false
		}
		seen[a] = true
	}
	return true
}

func selectOwner(probe func(int) bool) int {
	results := make(chan int, 2)
	for i := 0; i < 2; i++ {
		go func(index int) {
			if probe(index) {
				results <- index
			} else {
				results <- -1
			}
		}(i)
	}
	a, b := <-results, <-results
	if (a < 0) == (b < 0) {
		return -1
	}
	if a >= 0 {
		return a
	}
	return b
}

func forward(local net.Conn, c config, client *http.Client) {
	defer local.Close()
	index := selectOwner(func(i int) bool {
		r, err := client.Get("https://" + c.Controllers[i] + "/api/v1/ha/route/" + c.Site + "/agents")
		if err != nil {
			return false
		}
		defer r.Body.Close()
		return r.StatusCode == http.StatusNoContent
	})
	if index < 0 {
		return
	}
	remote, err := net.DialTimeout("tcp4", c.Endpoints[index]+":443", 3*time.Second)
	if err != nil {
		return
	}
	defer remote.Close()
	log.Printf("connection to collector %d", index+1)
	done := make(chan struct{}, 2)
	copyData := func(out, in net.Conn) { _, _ = io.Copy(out, in); done <- struct{}{} }
	go copyData(remote, local)
	go copyData(local, remote)
	<-done
}

func main() {
	if len(os.Args) != 2 {
		log.Fatal("one route file required")
	}
	f, err := os.Open(os.Args[1])
	if err != nil {
		log.Fatal("route file unreadable")
	}
	var c config
	dec := json.NewDecoder(f)
	dec.DisallowUnknownFields()
	if dec.Decode(&c) != nil || dec.Decode(new(any)) != io.EOF || !c.valid() {
		log.Fatal("invalid site or endpoint list")
	}
	f.Close()
	pem, err := os.ReadFile(c.CA)
	roots := x509.NewCertPool()
	if err != nil || !roots.AppendCertsFromPEM(pem) {
		log.Fatal("invalid controller CA bundle")
	}
	client := &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}},
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("redirect refused") }}
	listener, err := net.Listen("tcp4", "127.0.0.1:19443")
	if err != nil {
		log.Fatal(err)
	}
	slots := make(chan struct{}, 32)
	for {
		conn, err := listener.Accept()
		if err != nil {
			log.Fatal(err)
		}
		select {
		case slots <- struct{}{}:
			go func(sock net.Conn) { defer func() { <-slots }(); forward(sock, c, client) }(conn)
		default:
			conn.Close()
		}
	}
}
