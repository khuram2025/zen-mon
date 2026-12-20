package collectors

import (
	"bytes"
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"sort"
	"strings"
	"time"
	"unicode/utf8"
)

// Linux uses one native package database. Never execute a shell, contact a
// repository or upload descriptions, maintainer addresses or command output.
const linuxPackageLimit = 5000
const linuxQueryLimit = 8 << 20

type packageQuery struct {
	source, database, binary string
	args                     []string
}

var packageQueries = []packageQuery{
	{"dpkg", "/var/lib/dpkg/status", "/usr/bin/dpkg-query", []string{"-W", "-f=${binary:Package}\t${Version}\t${Architecture}\t${db:Status-Status}\n"}},
	{"rpm", "/usr/lib/sysimage/rpm", "/usr/bin/rpm", []string{"-qa", "--qf", "%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\n"}},
	{"rpm", "/var/lib/rpm", "/usr/bin/rpm", []string{"-qa", "--qf", "%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\n"}},
	{"pacman", "/var/lib/pacman/local", "/usr/bin/pacman", []string{"-Q"}},
	{"apk", "/lib/apk/db/installed", "", nil},
}

func installedLinuxPackages(ctx context.Context) ([]map[string]any, bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	for _, q := range packageQueries {
		if _, err := os.Stat(q.database); os.IsNotExist(err) {
			continue
		} else if err != nil {
			return nil, false, errors.New(q.source + " package database unavailable")
		}
		data, err := readPackageList(ctx, q)
		if err != nil || ctx.Err() != nil || len(data) > linuxQueryLimit {
			return nil, false, errors.New(q.source + " package query failed, timed out or exceeded the size limit")
		}
		return parsePackages(q.source, data)
	}
	return nil, false, errors.New("no supported Linux package database found")
}

func readPackageList(ctx context.Context, q packageQuery) ([]byte, error) {
	if q.source == "apk" {
		f, err := os.Open(q.database)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		return io.ReadAll(io.LimitReader(f, linuxQueryLimit+1))
	}
	cmd := exec.CommandContext(ctx, q.binary, q.args...)
	cmd.Env = []string{"LC_ALL=C", "PATH=/usr/sbin:/usr/bin:/sbin:/bin"}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err = cmd.Start(); err != nil {
		return nil, err
	}
	data, err := io.ReadAll(io.LimitReader(out, linuxQueryLimit+1))
	if err != nil || len(data) > linuxQueryLimit {
		_ = cmd.Process.Kill()
	}
	wait := cmd.Wait()
	if err != nil {
		return nil, err
	}
	return data, wait
}

type linuxPackage struct{ name, version, arch string }

// Reject broken snapshots as a whole. A partial successful-looking list could
// otherwise cause the controller to remove previously known software.
func parsePackages(source string, data []byte) ([]map[string]any, bool, error) {
	invalid := errors.New("invalid or empty " + source + " package inventory")
	if len(data) == 0 || len(data) > linuxQueryLimit || data[len(data)-1] != '\n' {
		return nil, false, invalid
	}
	var packages []linuxPackage
	var apk linuxPackage
	for raw := range bytes.SplitSeq(data, []byte{'\n'}) {
		line := string(raw)
		var p linuxPackage
		if source == "apk" {
			switch {
			case strings.HasPrefix(line, "P:"):
				if apk.name != "" {
					return nil, false, invalid
				}
				apk.name = line[2:]
			case strings.HasPrefix(line, "V:"):
				apk.version = line[2:]
			case strings.HasPrefix(line, "A:"):
				apk.arch = line[2:]
			case line == "" && apk != (linuxPackage{}):
				p, apk = apk, linuxPackage{}
			}
			if line != "" || p == (linuxPackage{}) {
				continue
			}
		} else {
			if line == "" {
				continue
			}
			fields := strings.Split(line, "\t")
			switch source {
			case "dpkg":
				if len(fields) != 4 {
					return nil, false, invalid
				}
				switch fields[3] {
				case "not-installed", "config-files":
					continue
				case "installed", "triggers-awaited", "triggers-pending":
				default:
					return nil, false, invalid
				}
				p = linuxPackage{fields[0], fields[1], fields[2]}
			case "rpm":
				if len(fields) != 3 {
					return nil, false, invalid
				}
				if fields[0] == "gpg-pubkey" {
					continue
				}
				p = linuxPackage{fields[0], strings.TrimPrefix(fields[1], "0:"), fields[2]}
			case "pacman":
				fields = strings.Fields(line)
				if len(fields) != 2 {
					return nil, false, invalid
				}
				p = linuxPackage{fields[0], fields[1], ""}
			default:
				return nil, false, invalid
			}
		}
		if p.name == "" || p.version == "" || (p.arch == "" && source != "pacman") ||
			!utf8.ValidString(p.name+p.version+p.arch) || strings.ContainsAny(p.name+p.version+p.arch, "\x00\r\t ") ||
			len(p.name) > 255 || len(p.version) > 128 || len(p.arch) > 16 {
			return nil, false, invalid
		}
		packages = append(packages, p)
	}
	if len(packages) == 0 {
		return nil, false, invalid
	}
	sort.Slice(packages, func(i, j int) bool {
		a, b := packages[i], packages[j]
		if x, y := strings.ToLower(a.name), strings.ToLower(b.name); x != y {
			return x < y
		}
		if a.name != b.name {
			return a.name < b.name
		}
		if a.version != b.version {
			return a.version < b.version
		}
		return a.arch < b.arch
	})
	cut := len(packages) > linuxPackageLimit
	if cut {
		packages = packages[:linuxPackageLimit]
	}
	rows := make([]map[string]any, 0, len(packages))
	for _, p := range packages {
		row := map[string]any{"package_name": p.name, "version": p.version, "source": source}
		if p.arch != "" {
			row["architecture"] = p.arch
		}
		rows = append(rows, row)
	}
	return rows, cut, nil
}
