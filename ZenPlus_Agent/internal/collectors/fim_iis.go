package collectors

import (
	"bytes"
	"encoding/xml"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"zenplus-agent/internal/config"
)

// IIS site folders (file_integrity.iis_sites, the IIS preset): the folders
// of the sites in IIS's own configuration are watched as well as the
// policy's paths, so a site added later is watched without a policy change.
// The configuration folder itself (applicationHost.config: sites, application
// pools, authentication, handlers) is watched without its subfolders.
//
// The file is opened through the guarded handle (local fixed volume, no link
// or junction on the path) and read to at most 8 MiB; a larger file or one
// that is not well-formed XML is an error and adds no folder. Only the
// physicalPath attributes of virtual directories are used, never anything
// else of the file. Only the system path variables in iisVars are expanded:
// a path with any other %variable% is skipped and never reported (its value
// could be anything). A folder that is not an exact local drive-letter path
// is skipped too. The rest pass the same checks as a policy path (this host's
// file check allow/deny) and count towards the 20 folders: the configuration
// folder first, then the sites in file order; a folder inside another watched
// folder adds nothing; sites beyond the limit are counted, not listed.

const (
	fimIISMaxConfigBytes = 8 << 20
	fimIISMaxSites       = 100
	fimIISRefresh        = 5 * time.Minute
)

// fimIIS is what the engine read from IIS's configuration.
type fimIIS struct {
	readAt  time.Time
	roots   []config.FileIntegrityPath
	state   string // "ok", "not_installed", "error"
	err     string
	sites   int
	skipped iisSkipped
}

// iisSkipped counts site folders left out, by reason (reported, never their paths).
type iisSkipped struct {
	Variable int `json:"variable"`  // a %variable% other than the system path ones
	NotLocal int `json:"not_local"` // not an exact local drive-letter folder
	Limit    int `json:"limit"`     // beyond 100 sites read or the 20 watched folders
}

func (s iisSkipped) total() int { return s.Variable + s.NotLocal + s.Limit }

// iisVars: the only variables expanded in a physicalPath (system paths).
var iisVars = map[string]bool{"systemdrive": true, "systemroot": true, "windir": true, "programfiles": true,
	"programfiles(x86)": true, "programw6432": true, "programdata": true}

var envVar = regexp.MustCompile(`%([^%]*)%`)

// iisExpand replaces the system path variables (IIS stores
// %SystemDrive%\inetpub\wwwroot); false when the path names any other
// variable or one with no value.
func iisExpand(p string, getenv func(string) string) (string, bool) {
	ok := true
	out := envVar.ReplaceAllStringFunc(p, func(m string) string {
		name := m[1 : len(m)-1]
		if !iisVars[strings.ToLower(name)] {
			ok = false
			return ""
		}
		v := getenv(name)
		if v == "" {
			ok = false
		}
		return v
	})
	return out, ok && !strings.Contains(out, "%")
}

// iisSiteFolders: the distinct physicalPath folders of applicationHost.config
// (expanded, trailing separators trimmed), in file order, at most
// fimIISMaxSites; malformed XML is an error.
func iisSiteFolders(data []byte, getenv func(string) string) (folders []string, skipped iisSkipped, err error) {
	d := xml.NewDecoder(bytes.NewReader(data))
	d.Strict = true
	seen := map[string]bool{}
	for {
		tok, err := d.Token()
		if errors.Is(err, io.EOF) {
			return folders, skipped, nil
		}
		if err != nil {
			return nil, iisSkipped{}, err
		}
		el, ok := tok.(xml.StartElement)
		if !ok || el.Name.Local != "virtualDirectory" {
			continue
		}
		for _, a := range el.Attr {
			if a.Name.Local != "physicalPath" {
				continue
			}
			p, ok := iisExpand(strings.TrimSpace(a.Value), getenv)
			p = strings.TrimRight(p, `\/`)
			switch {
			case !ok || p == "":
				skipped.Variable++
			case seen[fimKey(p)]:
			case len(folders) >= fimIISMaxSites:
				skipped.Limit++
			default:
				seen[fimKey(p)] = true
				folders = append(folders, p)
			}
		}
	}
}

// iisRoots: the configuration folder (first, so it always has a place),
// then the folders of the sites, outermost first, without folders inside
// another one.
func iisRoots(configDir string, sites []string) []config.FileIntegrityPath {
	sorted := append([]string(nil), sites...)
	sort.SliceStable(sorted, func(i, j int) bool { return len(sorted[i]) < len(sorted[j]) })
	var out []config.FileIntegrityPath
	if configDir != "" {
		out = append(out, config.FileIntegrityPath{Path: configDir, Recursive: false})
	}
	for _, s := range sorted {
		inside := false
		for _, r := range out {
			if r.Recursive && under(s, r.Path) {
				inside = true
				break
			}
		}
		if !inside {
			out = append(out, config.FileIntegrityPath{Path: s, Recursive: true})
		}
	}
	return out
}

// readIIS refreshes what the engine knows of IIS's configuration (at most
// every fimIISRefresh).
func (e *FimEngine) readIIS(now time.Time) *fimIIS {
	if e.iis != nil && now.Sub(e.iis.readAt) < fimIISRefresh && now.After(e.iis.readAt) {
		return e.iis
	}
	st := &fimIIS{readAt: now}
	e.iis = st
	dir := e.iisConfigDir()
	if dir == "" {
		st.state = "not_installed"
		return st
	}
	f, _, refused := openGuardedPath(filepath.Join(dir, "applicationHost.config"), false)
	switch refused {
	case "":
	case imageNotFound:
		st.state = "not_installed"
		return st
	default:
		st.state, st.err = "error", "the IIS configuration could not be opened ("+refused+")"
		return st
	}
	data, err := io.ReadAll(io.LimitReader(f, fimIISMaxConfigBytes+1))
	f.Close()
	switch {
	case err != nil:
		st.state, st.err = "error", "the IIS configuration could not be read"
		return st
	case len(data) > fimIISMaxConfigBytes:
		st.state, st.err = "error", "the IIS configuration is larger than 8 MiB"
		return st
	}
	sites, skipped, err := iisSiteFolders(data, os.Getenv)
	if err != nil {
		st.state, st.err = "error", "the IIS configuration is not well-formed XML"
		return st
	}
	local := sites[:0]
	for _, s := range sites {
		if e.allowed(s) {
			local = append(local, s)
		} else {
			skipped.NotLocal++
		}
	}
	st.state, st.sites, st.skipped = "ok", len(local), skipped
	st.roots = iisRoots(dir, local)
	return st
}

// iisConfigDir: %windir%\System32\inetsrv\config, "" where there is none.
func (e *FimEngine) iisConfigDir() string {
	if e.IISConfigDir != nil {
		return e.IISConfigDir()
	}
	return platformIISConfigDir()
}
