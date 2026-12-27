package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"time"
	"unicode/utf8"
)

// Only allow a device presenting a certificate for its assigned source address.
// A device must retry a failed upload. Never queue plaintext configurations.
func (w *worker) backup(ctx context.Context) error {
	conf, err := roleTLS()
	if err != nil {
		return err
	}
	ca, err := os.ReadFile("/etc/zenplus-sensor/device-ca.crt")
	if err != nil {
		return err
	}
	conf.ClientCAs = x509.NewCertPool()
	if !conf.ClientCAs.AppendCertsFromPEM(ca) {
		return errors.New("missing device trust")
	}
	conf.ClientAuth = tls.RequireAndVerifyClientCert
	addr, err := bindAddress(8443)
	if err != nil {
		return err
	}
	slots := make(chan struct{}, 8)
	h := http.HandlerFunc(func(out http.ResponseWriter, in *http.Request) {
		peer, _, _ := net.SplitHostPort(in.RemoteAddr)
		if in.Method != "POST" || in.URL.Path != "/running" || !w.allowed[peer] || in.TLS == nil || len(in.TLS.VerifiedChains) == 0 ||
			in.TLS.PeerCertificates[0].VerifyHostname(peer) != nil {
			w.loss.Add(1)
			out.WriteHeader(403)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			out.WriteHeader(429)
			return
		}
		blob, e := io.ReadAll(http.MaxBytesReader(out, in.Body, 512000))
		if e != nil || len(blob) == 0 || !utf8.Valid(blob) {
			out.WriteHeader(400)
			return
		}
		body := map[string]any{"site": w.grant.Site, "source": peer, "epoch": w.grant.Epoch, "content": string(blob)}
		if e = w.c.doJSON(in.Context(), http.MethodPost, "/api/v1/sensor/collector/ncm/backup", body, nil, ""); e != nil {
			w.failures.Add(1)
			out.WriteHeader(503)
			return
		}
		w.sent.Add(1)
		out.WriteHeader(204)
	})
	s := &http.Server{Addr: addr, Handler: h, TLSConfig: conf, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 20 * time.Second, WriteTimeout: 40 * time.Second, IdleTimeout: 30 * time.Second}
	stop := context.AfterFunc(ctx, func() { s.Close() })
	defer stop()
	return s.ListenAndServeTLS("", "")
}
