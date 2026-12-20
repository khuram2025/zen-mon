package collectors

import (
	"context"
	"fmt"
	"strings"
	"testing"
)

func TestPackageInventory(t *testing.T) {
	for _, tc := range []struct{ source, data, name, version, arch string }{
		{"dpkg", "unused\t1\tall\tconfig-files\nlibc6:amd64\t2:2.39-0ubuntu8.1\tamd64\tinstalled\n", "libc6:amd64", "2:2.39-0ubuntu8.1", "amd64"},
		{"rpm", "gpg-pubkey\t0:ab-ff\t(none)\nopenssl\t1:3.2.2-4.el9\tx86_64\n", "openssl", "1:3.2.2-4.el9", "x86_64"},
		{"rpm", "zlib\t0:1.2-1\tnoarch\n", "zlib", "1.2-1", "noarch"},
		{"pacman", "systemd 257.1-2\n", "systemd", "257.1-2", ""},
		{"apk", "P:busybox\nV:1.36.1-r30\nA:x86_64\nT:discard this\n\n", "busybox", "1.36.1-r30", "x86_64"},
	} {
		rows, cut, err := parsePackages(tc.source, []byte(tc.data))
		if err != nil || cut || len(rows) != 1 {
			t.Fatalf("%s: rows=%v cut=%v err=%v", tc.source, rows, cut, err)
		}
		p := rows[0]
		if p["source"] != tc.source || p["package_name"] != tc.name || p["version"] != tc.version || (tc.arch != "" && p["architecture"] != tc.arch) || len(p) > 4 {
			t.Fatal(p)
		}
	}
}

func TestPackageInventoryNeverAcceptsPartialQuery(t *testing.T) {
	for _, data := range []string{"", "only\t1\tamd64\tconfig-files\n", "ok\t1\tamd64\tinstalled\nshort\n", "ok\t1\tamd64\tinstalled\nx\t1\tall\thalf-installed\n", "broken\t1\tamd64\tinstalled", "zero\t\tall\tinstalled\n"} {
		if rows, _, err := parsePackages("dpkg", []byte(data)); err == nil || len(rows) != 0 {
			t.Fatal("partial inventory accepted")
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, _, err := installedLinuxPackages(ctx); err == nil {
		t.Fatal("cancel ignored")
	}
}

func TestPackageInventoryBoundAndOrder(t *testing.T) {
	var b strings.Builder
	for i := linuxPackageLimit; i > 0; i-- {
		fmt.Fprintf(&b, "pkg-%04d 1\n", i)
	}
	rows, cut, err := parsePackages("pacman", []byte(b.String()))
	if err != nil || len(rows) != linuxPackageLimit || cut {
		t.Fatal("complete inventory should fit")
	}
	rows, cut, err = parsePackages("pacman", []byte(b.String()+"aaa 2\n"))
	if err != nil || len(rows) != linuxPackageLimit || !cut || rows[0]["package_name"] != "aaa" {
		t.Fatal("large inventory not sorted or capped")
	}
}
