package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/tls"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"github.com/google/uuid"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"

	g "github.com/gosnmp/gosnmp"
	"github.com/zenplus/poller/internal/netflow"
	"github.com/zenplus/poller/internal/sflow"
)

func bindAddress(port int) (string, error) {
	a, err := netip.ParseAddr(os.Getenv("ZENPLUS_COLLECTOR_BIND"))
	if err != nil || a.IsUnspecified() || a.IsMulticast() {
		return "", errors.New("set a specific LAN bind address")
	}
	return net.JoinHostPort(a.String(), strconv.Itoa(port)), nil
}
func roleTLS() (*tls.Config, error) {
	pair, e := tls.LoadX509KeyPair(env("ZENPLUS_COLLECTOR_CERT", "/etc/zenplus-sensor/lan.crt"), env("ZENPLUS_COLLECTOR_KEY", "/etc/zenplus-sensor/lan.key"))
	if e != nil {
		return nil, e
	}
	return &tls.Config{Certificates: []tls.Certificate{pair}, MinVersion: tls.VersionTLS12}, nil
}
func (w *worker) listen(ctx context.Context) error {
	if w.role == "syslog" {
		if w.grant.Legacy {
			return w.udp(ctx, 514)
		}
		return w.syslogTLS(ctx)
	}
	return w.udp(ctx, map[string]int{"traps": 162, "netflow": 2055, "sflow": 6343}[w.role])
}
func (w *worker) udp(ctx context.Context, port int) error {
	addr, e := bindAddress(port)
	if e != nil {
		return e
	}
	ep, e := net.ResolveUDPAddr("udp", addr)
	if e != nil {
		return e
	}
	sock, e := net.ListenUDP("udp", ep)
	if e != nil {
		return e
	}
	defer sock.Close()
	_ = sock.SetReadBuffer(16 << 20)
	dropped, e := accountKernelDrops(sock)
	if e != nil {
		return e
	}
	oob := make([]byte, 256)
	stop := context.AfterFunc(ctx, func() { sock.Close() })
	defer stop()
	cache9 := netflow.NewV9TemplateCache()
	cache10 := netflow.NewV9TemplateCache()
	buf := make([]byte, 65535)
	for {
		n, aux, _, peer, e := sock.ReadMsgUDPAddrPort(buf, oob)
		if e != nil {
			return e
		}
		if nloss := dropped(oob[:aux]); nloss != 0 {
			w.kernelDrops.Add(uint64(nloss))
		}
		src := peer.Addr().Unmap()
		if !w.allowed[src.String()] {
			w.loss.Add(1)
			continue
		}
		if e = w.decode(src, buf[:n], cache9, cache10); e != nil {
			w.fail("udp_decode")
		}
	}
}

var sensitiveLog = regexp.MustCompile("(?i)(authorization|token|api[_-]?key|password|passwd|secret|community|cookie|bearer)\\b")

func (w *worker) logEvent(src string, b []byte) {
	msg := strings.TrimSpace(strings.ToValidUTF8(string(b), "?"))
	if sensitiveLog.MatchString(msg) {
		msg = "[sensitive event suppressed]"
	}
	if len(msg) > 4096 {
		msg = msg[:4096]
	}
	w.emit(src, map[string]any{"message": msg})
}
func (w *worker) decode(src netip.Addr, buf []byte, c9, c10 *netflow.V9TemplateCache) (err error) {
	defer func() {
		if recover() != nil {
			err = errors.New("invalid exporter packet")
		}
	}()
	if len(buf) < 2 {
		return errors.New("short packet")
	}
	now := time.Now().UTC()
	var flows []netflow.Record
	switch w.role {
	case "syslog":
		w.logEvent(src.String(), buf)
		return nil
	case "traps":
		s := &g.GoSNMP{}
		packet, e := s.UnmarshalTrap(buf, false)
		if e != nil || packet == nil || (packet.PDUType != g.SNMPv2Trap && packet.PDUType != g.Trap) {
			return errors.New("invalid trap")
		}
		oids := []string{}
		trap := ""
		for _, v := range packet.Variables {
			if len(oids) >= 64 {
				break
			}
			oids = append(oids, v.Name)
			if strings.TrimPrefix(v.Name, ".") == "1.3.6.1.6.3.1.1.4.1.0" && v.Type == g.ObjectIdentifier {
				trap = fmt.Sprint(v.Value)
			}
		}
		w.emit(src.String(), map[string]any{"oids": oids, "trap": trap, "version": int(packet.Version)})
		return nil
	case "sflow":
		d, e := sflow.Decode(buf, src, w.grant.Sensor, now)
		if e != nil {
			return e
		}
		flows = d.Records
	case "netflow":
		switch binary.BigEndian.Uint16(buf) {
		case 5:
			p, e := netflow.ParseV5(buf, src, w.grant.Sensor, now)
			if e != nil {
				return e
			}
			flows = p.Records
		case 9:
			flows, _, err = netflow.ParseV9(buf, src, w.grant.Sensor, now, c9)
		case 10:
			flows, _, err = netflow.ParseIPFIX(buf, src, w.grant.Sensor, now, c10)
		default:
			return errors.New("unsupported export version")
		}
		if err != nil {
			return err
		}
	}
	for _, f := range flows {
		a, b := f.SrcAddr, f.DstAddr
		if a == nil {
			a = f.SrcAddr6
		}
		if b == nil {
			b = f.DstAddr6
		}
		w.emit(src.String(), map[string]any{"src": a.String(), "dst": b.String(), "sport": f.SrcPort, "dport": f.DstPort, "proto": f.Protocol, "bytes": f.Bytes, "packets": f.Packets, "sample": f.SamplingInterval, "version": f.FlowVersion, "sequence": f.FlowSequence, "domain": f.ObservationDomain, "flags": f.TCPFlags, "tos": f.TOS, "input": f.InputSNMP, "output": f.OutputSNMP, "end": f.Timestamp.Unix()})
	}
	return nil
}
func (w *worker) syslogTLS(ctx context.Context) error {
	conf, e := roleTLS()
	if e != nil {
		return e
	}
	addr, e := bindAddress(6514)
	if e != nil {
		return e
	}
	ln, e := tls.Listen("tcp", addr, conf)
	if e != nil {
		return e
	}
	defer ln.Close()
	stop := context.AfterFunc(ctx, func() { ln.Close() })
	defer stop()
	sem := make(chan struct{}, 256)
	defer func() {
		for i := 0; i < cap(sem); i++ {
			sem <- struct{}{}
		}
	}()
	for {
		conn, e := ln.Accept()
		if e != nil {
			return e
		}
		src, _, _ := net.SplitHostPort(conn.RemoteAddr().String())
		if !w.allowed[src] {
			w.loss.Add(1)
			conn.Close()
			continue
		}
		select {
		case sem <- struct{}{}:
		default:
			w.loss.Add(1)
			conn.Close()
			continue
		}
		go func() {
			defer func() { <-sem }()
			defer conn.Close()
			stop := context.AfterFunc(ctx, func() { conn.Close() })
			defer stop()
			r := bufio.NewReaderSize(conn, 4096)
			for {
				conn.SetReadDeadline(time.Now().Add(60 * time.Second))
				header, e := r.ReadSlice(' ')
				if e != nil || len(header) > 6 {
					return
				}
				n, e := strconv.Atoi(string(header[:len(header)-1]))
				if e != nil || n <= 0 || n > 65535 {
					w.fail("syslog_framing")
					return
				}
				data := make([]byte, n)
				if _, e = io.ReadFull(r, data); e != nil {
					return
				}
				w.logEvent(src, data)
			}
		}()
	}
}

var resultPath = regexp.MustCompile("^/api/v1/agents/commands/[a-f0-9-]{36}/result$")
var packagePath = regexp.MustCompile("^/api/v1/agents/packages/(linux/|windows/)?versions/[0-9]+[.][0-9]+[.][0-9]+$")

func relayAllowed(role, method, path string) bool {
	if role == "apm" {
		return method == "POST" && path == "/v1/traces"
	}
	if role != "agents" || !strings.HasPrefix(path, "/api/v1/agents/") {
		return false
	}
	suffix := strings.TrimPrefix(path, "/api/v1/agents/")
	if method == "GET" {
		return suffix == "config" || suffix == "packages/manifest" || suffix == "packages/windows/latest" || suffix == "packages/linux/latest" || packagePath.MatchString(path)
	}
	if method != "POST" {
		return false
	}
	switch suffix {
	case "enroll", "heartbeat", "results/host", "commands/poll", "apm/enroll", "apm/discovery":
		return true
	}
	return resultPath.MatchString(path)
}
func (w *worker) relay(ctx context.Context) error {
	u, e := url.Parse(w.c.baseURL)
	if e != nil || u.Scheme != "https" {
		return errors.New("invalid origin")
	}
	conf, e := roleTLS()
	if e != nil {
		return e
	}
	port := 443
	if w.role == "apm" {
		port = 4318
	}
	addr, e := bindAddress(port)
	if e != nil {
		return e
	}
	rproxy := httputil.ReverseProxy{ErrorHandler: func(out http.ResponseWriter, req *http.Request, err error) {
		if req.Context().Err() == nil {
			w.fail(failureKind("relay", err))
		}
		out.WriteHeader(http.StatusBadGateway)
	}, Transport: w.c.httpClient.Transport, Rewrite: func(r *httputil.ProxyRequest) {
		r.SetURL(u)
		r.Out.Header.Del("X-ZenPlus-Origin")
		r.Out.Host = u.Host
		r.Out.Header = make(http.Header)
		for _, k := range []string{"Content-Type", "Content-Encoding", "Accept", "Authorization", "X-Agent-Id", "If-None-Match", "X-API-Key", "X-ZenPlus-Token", "Range", "Idempotency-Key"} {
			if v := r.In.Header.Get(k); v != "" {
				r.Out.Header.Set(k, v)
			}
		}
		if value := r.In.Header.Get("X-ZenPlus-Origin"); value != "" {
			r.Out.Header.Set("X-ZenPlus-Origin", value)
		}
	}, ModifyResponse: func(resp *http.Response) error {
		if resp.StatusCode >= 300 && resp.StatusCode < 400 && resp.StatusCode != 304 {
			return errors.New("redirect refused")
		}
		if resp.StatusCode < 300 {
			w.sent.Add(1)
		} else if resp.StatusCode >= 400 {
			w.fail(fmt.Sprintf("%s_http_%d", relayKind(resp.Request), resp.StatusCode))
		}
		return nil
	}}
	limit := make(chan struct{}, 128)
	cache := &releaseCache{}
	handler := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		src, _, _ := net.SplitHostPort(r.RemoteAddr)
		if !w.allowed[src] || r.URL.RawPath != "" || r.URL.IsAbs() || !relayAllowed(w.role, r.Method, r.URL.Path) || r.Header.Get("Upgrade") != "" {
			w.loss.Add(1)
			rw.WriteHeader(403)
			return
		}
		select {
		case limit <- struct{}{}:
			defer func() { <-limit }()
		default:
			rw.WriteHeader(429)
			return
		}
		if w.role == "agents" && cache.serve(w, rw, r) {
			return
		}
		r.Body = http.MaxBytesReader(rw, r.Body, 16<<20)
		r.Header.Del("X-ZenPlus-Origin")
		if r.URL.Path == "/api/v1/agents/enroll" || r.URL.Path == "/api/v1/agents/heartbeat" {
			if r.Header.Get("Content-Encoding") != "" {
				rw.WriteHeader(415)
				return
			}
			b, err := io.ReadAll(io.LimitReader(r.Body, (1<<20)+1))
			r.Body.Close()
			if err != nil || len(b) > 1<<20 {
				rw.WriteHeader(413)
				return
			}
			r.Body = io.NopCloser(bytes.NewReader(b))
			epoch := strconv.FormatInt(w.grant.Epoch, 10)
			k := hmac.New(sha256.New, []byte(w.c.state.APIKey))
			k.Write([]byte("agent-origin-v1:" + epoch))
			prefix := strings.Join([]string{w.grant.Sensor, epoch, src, strconv.FormatInt(time.Now().Unix(), 10), uuid.NewString()}, "|")
			mac := hmac.New(sha256.New, k.Sum(nil))
			digest := sha256.Sum256(b)
			mac.Write([]byte(strings.Join([]string{prefix, r.URL.Path, r.Header.Get("X-Agent-Id"), hex.EncodeToString(digest[:])}, "|")))
			r.Header.Set("X-ZenPlus-Origin", prefix+"|"+hex.EncodeToString(mac.Sum(nil)))
		}
		rproxy.ServeHTTP(rw, r)
	})
	srv := &http.Server{Addr: addr, Handler: handler, TLSConfig: conf, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second, WriteTimeout: 2 * time.Minute, IdleTimeout: 45 * time.Second, MaxHeaderBytes: 16384}
	stop := context.AfterFunc(ctx, func() { srv.Close() })
	defer stop()
	return srv.ListenAndServeTLS("", "")
}
