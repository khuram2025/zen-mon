package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"time"
)

// One immutable, independently release-signed Linux package per site identity.
// Never cache manifests, authorization decisions, redirects or unsigned files.
// Only immutable Windows packages checked with Authenticode against the
// Zentryc LLC publisher and matched to the appliance catalog may be pinned.
// Other versions use the origin. The endpoint still verifies Authenticode.
var windowsPins = map[string]string{
	"/api/v1/agents/packages/windows/versions/1.19.3?flavor=core": "4555e25f42d96b7ca1b6834e49dc771a852e9dfb69e036754b85c2319cebcded",
	"/api/v1/agents/packages/windows/versions/1.19.3":             "d279de12f712a0f470efedcf2ce8a49c5afbcb279649566abdc8c67c903bcc87",
}
var signedLinuxPath = regexp.MustCompile("^/api/v1/agents/packages/linux/versions/([0-9]{1,9}[.][0-9]{1,9}[.][0-9]{1,9})$")

type linuxOffer struct {
	Platform  string
	Arch      string
	Flavor    string
	Latest    string `json:"latest_version"`
	File      string `json:"file_name"`
	Size      int64  `json:"file_size"`
	URL       string `json:"download_url"`
	SHA256    string
	Signature string
}

func (m linuxOffer) valid(v string, k ed25519.PublicKey) bool {
	if m.Platform != "linux" || m.Arch != "amd64" || m.Flavor != "full" || m.Latest != v || m.File != "zenplus-agent-"+v+".tar.gz" || m.Size < 1 || m.Size > 64<<20 || m.URL != "/api/v1/agents/packages/linux/versions/"+v || len(m.SHA256) != 64 {
		return false
	}
	sig, e := base64.StdEncoding.DecodeString(m.Signature)
	msg := fmt.Sprintf("zenplus-linux-amd64-v1\n%s\n%d\n%s\n", v, m.Size, m.SHA256)
	return e == nil && len(k) == ed25519.PublicKeySize && ed25519.Verify(k, []byte(msg), sig)
}

type releaseCache struct{ mu sync.Mutex }

func verifiedPackage(f *os.File, offer linuxOffer) bool {
	h := sha256.New()
	n, e := io.Copy(h, io.LimitReader(f, offer.Size+1))
	return e == nil && n == offer.Size && hex.EncodeToString(h.Sum(nil)) == offer.SHA256
}
func (cache *releaseCache) windows(w *worker, out http.ResponseWriter, r *http.Request, pin string) bool {
	cache.mu.Lock()
	defer cache.mu.Unlock()
	p := filepath.Join(w.dir, "windows-"+pin+".exe")
	serve := func(f *os.File, hit string) {
		out.Header().Set("Content-Type", "application/octet-stream")
		out.Header().Set("Cache-Control", "private, no-store")
		out.Header().Set("X-Collector-Cache", hit)
		http.ServeContent(out, r, "zenplus-agent.exe", time.Time{}, f)
		w.sent.Add(1)
	}
	const maxPkg = 128 << 20
	if f, e := os.Open(p); e == nil {
		defer f.Close()
		if st, err := f.Stat(); err == nil && st.Size() > 0 && st.Size() <= maxPkg && verifiedPackage(f, linuxOffer{Size: st.Size(), SHA256: pin}) {
			serve(f, "hit")
			return true
		}
		w.fail("windows_cache")
	}
	bad := func() bool { w.fail("windows_package"); out.WriteHeader(502); return true }
	req, e := http.NewRequestWithContext(r.Context(), "GET", w.c.baseURL+r.URL.RequestURI(), nil)
	if e != nil {
		return bad()
	}
	resp, e := w.c.httpClient.Do(req)
	if e != nil {
		return bad()
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return bad()
	}
	f, e := os.OpenFile(p+".part", os.O_CREATE|os.O_TRUNC|os.O_RDWR, 0600)
	if e != nil {
		return bad()
	}
	defer f.Close()
	defer os.Remove(p + ".part")
	n, e := io.Copy(f, io.LimitReader(resp.Body, maxPkg+1))
	if e != nil || n == 0 || n > maxPkg || f.Sync() != nil {
		return bad()
	}
	if _, e = f.Seek(0, io.SeekStart); e != nil || !verifiedPackage(f, linuxOffer{Size: n, SHA256: pin}) {
		return bad()
	}
	if os.Rename(p+".part", p) != nil || syncStateDirectory(w.dir) != nil {
		return bad()
	}
	serve(f, "miss")
	return true
}
func (cache *releaseCache) serve(w *worker, out http.ResponseWriter, r *http.Request) bool {
	if pin := windowsPins[r.URL.RequestURI()]; pin != "" && r.Method == "GET" {
		return cache.windows(w, out, r, pin)
	}
	match := signedLinuxPath.FindStringSubmatch(r.URL.Path)
	if match == nil || r.Method != "GET" || r.URL.RawQuery != "" {
		return false
	}
	key, e := releasePublicKey()
	if e != nil {
		out.WriteHeader(503)
		return true
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	path := filepath.Join(w.dir, "linux.pkg")
	v := match[1]
	var offer linuxOffer
	serve := func(f *os.File, state string) {
		out.Header().Set("Content-Type", "application/gzip")
		out.Header().Set("X-Collector-Cache", state)
		out.Header().Set("Cache-Control", "private, no-store")
		http.ServeContent(out, r, offer.File, time.Time{}, f)
		w.sent.Add(1)
	}
	if meta, err := os.ReadFile(path + ".json"); err == nil && json.Unmarshal(meta, &offer) == nil && offer.valid(v, key) {
		if f, err := os.Open(path); err == nil {
			defer f.Close()
			if verifiedPackage(f, offer) {
				serve(f, "hit")
				return true
			}
			w.fail("linux_cache")
		}
	}
	ctx, cancel := context.WithTimeout(r.Context(), 45*time.Second)
	defer cancel()
	get := func(p string) (*http.Response, error) {
		req, err := http.NewRequestWithContext(ctx, "GET", w.c.baseURL+p, nil)
		if err != nil {
			return nil, err
		}
		return w.c.httpClient.Do(req)
	}
	unavailable := func() bool { w.fail("linux_package"); out.WriteHeader(http.StatusBadGateway); return true }
	manifest, err := get("/api/v1/agents/packages/manifest?platform=linux&flavor=full&arch=amd64&version=" + v)
	if err != nil {
		return unavailable()
	}
	defer manifest.Body.Close()
	offer = linuxOffer{}
	meta, err := io.ReadAll(io.LimitReader(manifest.Body, 32769))
	if err != nil || manifest.StatusCode != 200 || len(meta) > 32768 || json.Unmarshal(meta, &offer) != nil || !offer.valid(v, key) {
		return unavailable()
	}
	resp, err := get(offer.URL)
	if err != nil {
		return unavailable()
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return unavailable()
	}
	f, err := os.OpenFile(path+".tmp", os.O_CREATE|os.O_TRUNC|os.O_RDWR, 0600)
	if err != nil {
		return unavailable()
	}
	defer f.Close()
	defer os.Remove(path + ".tmp")
	n, err := io.Copy(f, io.LimitReader(resp.Body, offer.Size+1))
	if err != nil || n != offer.Size || f.Sync() != nil {
		return unavailable()
	}
	if _, err = f.Seek(0, io.SeekStart); err != nil || !verifiedPackage(f, offer) {
		return unavailable()
	}
	if os.WriteFile(path+".new", meta, 0600) != nil || os.Rename(path+".tmp", path) != nil || os.Rename(path+".new", path+".json") != nil || syncStateDirectory(w.dir) != nil {
		return unavailable()
	}
	serve(f, "miss")
	return true
}
