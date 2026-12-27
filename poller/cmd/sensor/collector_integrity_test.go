package main

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"testing"
)

func TestCollectorExactCountersAndFullDisk(t *testing.T) {
	key, _ := aes.NewCipher(make([]byte, 32))
	a, _ := cipher.NewGCM(key)
	w := worker{role: "interfaces", dir: t.TempDir(), grant: roleGrant{Site: "a"}, cipher: a, maxBytes: 1}
	rows := []observation{{At: 1, Data: map[string]any{"in_octets": uint64(18446744073709551613)}}}
	if err := w.store(rows); err == nil {
		t.Fatal("accepted oversized batch")
	}
	if entries, err := os.ReadDir(w.dir); err != nil || len(entries) > 0 {
		t.Fatal("partial spool write")
	}
	raw, err := w.seal(block{Site: "a", Records: rows})
	if err != nil {
		t.Fatal(err)
	}
	b, err := w.open(raw)
	if err != nil {
		t.Fatal(err)
	}
	payload, _ := json.Marshal(b)
	if !bytes.Contains(payload, []byte("18446744073709551613")) {
		t.Fatal("counter rounded")
	}
	raw[len(raw)-1] ^= 1
	if _, err = w.open(raw); err == nil {
		t.Fatal("corrupt batch accepted")
	}
}

func TestCachedLinuxRequiresReleaseSignature(t *testing.T) {
	public, key, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	sum := fmt.Sprintf("%x", sha256.Sum256([]byte("123")))
	msg := "zenplus-linux-amd64-v1\n1.2.3\n3\n" + sum + "\n"
	m := linuxOffer{Platform: "linux", Flavor: "full", Arch: "amd64", Latest: "1.2.3", Size: 3, SHA256: sum,
		File: "zenplus-agent-1.2.3.tar.gz", URL: "/api/v1/agents/packages/linux/versions/1.2.3",
		Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(key, []byte(msg)))}
	if !m.valid("1.2.3", public) || m.valid("1.2.4", public) {
		t.Fatal("wrong version binding")
	}
	m.Size++
	if m.valid("1.2.3", public) {
		t.Fatal("altered size")
	}
}
