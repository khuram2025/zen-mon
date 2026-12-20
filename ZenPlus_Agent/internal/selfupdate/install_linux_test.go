//go:build linux

package selfupdate

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"fmt"
	"strings"
	"testing"
	"zenplus-agent/internal/client"
)

func TestLinuxPackageTrust(t *testing.T) {
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	digest := strings.Repeat("a", 64)
	m := Manifest{Platform: "linux", Arch: "amd64", Flavor: FlavorFull, LatestVersion: "1.19.6", FileSize: 321,
		FileName: "zenplus-agent-1.19.6.tar.gz", DownloadURL: "/api/v1/agents/packages/linux/versions/1.19.6", SHA256: digest}
	m.Signature = base64.StdEncoding.EncodeToString(ed25519.Sign(key, []byte(fmt.Sprintf("zenplus-linux-amd64-v1\n1.19.6\n321\n%s\n", digest))))
	if err := verifyOffer(m, pub); err != nil {
		t.Fatal(err)
	}
	if verifyLinuxOffer(m) == nil {
		t.Fatal("trusted unrelated signing key")
	}
	for _, alter := range []func(*Manifest){
		func(m *Manifest) { m.Signature = "" }, func(m *Manifest) { m.SHA256 = strings.Repeat("b", 64) },
		func(m *Manifest) { m.Platform = "windows" }, func(m *Manifest) { m.Arch = "arm64" },
		func(m *Manifest) { m.FileSize++ }, func(m *Manifest) { m.LatestVersion = "2.0.0" },
		func(m *Manifest) { m.FileName = "../zenplus-agent" }, func(m *Manifest) { m.DownloadURL = "https://example.org/agent" },
	} {
		bad := m
		alter(&bad)
		if verifyOffer(bad, pub) == nil {
			t.Fatal("accepted changed manifest")
		}
	}
	for _, url := range []string{"http://example.org", "https://example.org"} {
		c, err := client.New(url, "", strings.HasPrefix(url, "http:"), "", "")
		if err != nil {
			t.Fatal(err)
		}
		if _, err = c.ControllerOnly(); err == nil {
			t.Fatal("accepted insecure transport")
		}
	}
}

func TestLinuxExtraction(t *testing.T) {
	for _, tc := range []struct {
		names []string
		valid bool
	}{
		{[]string{"zenplus-agent", "README.txt"}, true},
		{[]string{"../zenplus-agent"}, false},
		{[]string{"zenplus-agent", "zenplus-agent"}, false},
		{[]string{"README.txt"}, false},
		{[]string{"zenplus-agent", "payload"}, false},
		{[]string{"symlink"}, false},
	} {
		var buf, out bytes.Buffer
		gz := gzip.NewWriter(&buf)
		tw := tar.NewWriter(gz)
		for _, name := range tc.names {
			if name == "symlink" {
				_ = tw.WriteHeader(&tar.Header{Name: "zenplus-agent", Typeflag: tar.TypeSymlink, Linkname: "other"})
				continue
			}
			if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0755, Size: 4}); err != nil {
				t.Fatal(err)
			}
			_, _ = tw.Write([]byte("good"))
		}
		_ = tw.Close()
		_ = gz.Close()
		err := extractBinary(&buf, &out)
		if (err == nil) != tc.valid || (tc.valid && out.String() != "good") {
			t.Errorf("%v: %v", tc.names, err)
		}
	}
}
