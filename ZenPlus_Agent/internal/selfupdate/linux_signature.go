package selfupdate

import (
	"crypto/ed25519"
	"encoding/base64"
	"fmt"
	"regexp"
	"runtime"
)

// Raw Ed25519 public key from updater/keys/zentryc-release.pub. The appliance
// distributes the release but cannot authorize new binaries with its TLS key.
const releaseKey = "hwZpk2+cPN57lhIbcsPAI3Xtx9MyfMPM5m3Ny81swF8="

var linuxVersion = regexp.MustCompile(`^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$`)

func verifyLinuxOffer(m Manifest) error {
	key, err := base64.StdEncoding.DecodeString(releaseKey)
	if err != nil || len(key) != ed25519.PublicKeySize || runtime.GOARCH != "amd64" {
		return fmt.Errorf("unsupported Linux update key or architecture")
	}
	return verifyOffer(m, key)
}

func verifyOffer(m Manifest, key ed25519.PublicKey) error {
	v := m.LatestVersion
	if !linuxVersion.MatchString(v) || m.Platform != "linux" || m.Arch != "amd64" || m.Flavor != FlavorFull ||
		m.FileName != "zenplus-agent-"+v+".tar.gz" || m.DownloadURL != "/api/v1/agents/packages/linux/versions/"+v ||
		m.FileSize <= 0 || m.FileSize > 64<<20 || len(m.SHA256) != 64 {
		return fmt.Errorf("invalid Linux package identity, size or appliance path")
	}
	sig, err := base64.StdEncoding.DecodeString(m.Signature)
	message := fmt.Sprintf("zenplus-linux-amd64-v1\n%s\n%d\n%s\n", v, m.FileSize, m.SHA256)
	if err != nil || !ed25519.Verify(key, []byte(message), sig) {
		return fmt.Errorf("invalid Linux release signature")
	}
	return nil
}
