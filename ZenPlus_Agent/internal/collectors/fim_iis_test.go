package collectors

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const iisConfigSample = `<?xml version="1.0" encoding="UTF-8"?>
<configuration>
  <system.applicationHost>
    <applicationPools><add name="DefaultAppPool" /></applicationPools>
    <sites>
      <site name="Default Web Site" id="1">
        <application path="/">
          <virtualDirectory path="/" physicalPath="%SystemDrive%\inetpub\wwwroot" />
        </application>
        <application path="/api" applicationPool="api">
          <virtualDirectory path="/" physicalPath="%SystemDrive%\inetpub\wwwroot\api\" />
        </application>
      </site>
      <site name="Shop" id="2">
        <application path="/">
          <virtualDirectory path="/" physicalPath="D:\Sites\Shop" />
          <virtualDirectory path="/img" physicalPath="%UNKNOWN_VAR%\img" />
          <virtualDirectory path="/x" physicalPath="d:\sites\shop" />
          <virtualDirectory path="/u" physicalPath="%USERPROFILE%\site" />
          <virtualDirectory path="/w" physicalPath="%windir%\%TEMP%" />
        </application>
      </site>
    </sites>
    <webLimits password="never read" />
  </system.applicationHost>
</configuration>`

func TestIISSiteFoldersAreReadFromThePhysicalPaths(t *testing.T) {
	env := func(k string) string {
		switch strings.ToLower(k) {
		case "systemdrive":
			return "C:"
		case "windir":
			return `C:\Windows`
		case "userprofile", "temp":
			return `C:\Users\someone` // set, but never expanded: not a system path variable
		}
		return ""
	}
	folders, skipped, err := iisSiteFolders([]byte(iisConfigSample), env)
	if err != nil {
		t.Fatal(err)
	}
	want := []string{`C:\inetpub\wwwroot`, `C:\inetpub\wwwroot\api`, `D:\Sites\Shop`}
	if strings.Join(folders, "|") != strings.Join(want, "|") || skipped != (iisSkipped{Variable: 3}) {
		t.Fatalf("folders %q skipped %+v", folders, skipped)
	}
	for _, bad := range []string{"<configuration><sites", "<a><b></a></b>", "<a x=1/>", "<a>&nope;</a>"} {
		if f, _, err := iisSiteFolders([]byte(bad), env); err == nil || f != nil {
			t.Fatalf("malformed XML %q is an error with no folders", bad)
		}
	}
	var many strings.Builder
	many.WriteString("<c>")
	for i := 0; i < fimIISMaxSites+7; i++ {
		many.WriteString(`<virtualDirectory physicalPath="C:\s\` + strings.Repeat("x", i+1) + `"/>`)
	}
	many.WriteString("</c>")
	f, sk, err := iisSiteFolders([]byte(many.String()), env)
	if err != nil || len(f) != fimIISMaxSites || sk.Limit != 7 {
		t.Fatalf("limit: %d folders, %+v, %v", len(f), sk, err)
	}
}

func TestIISRootsLeaveOutFoldersInsideAnother(t *testing.T) {
	sep := string(filepath.Separator)
	a, b, c := sep+"w", sep+"w"+sep+"api", sep+"shop"
	roots := iisRoots(sep+"cfg", []string{b, a, c, sep + "cfg" + sep + "site"})
	got := []string{}
	for _, r := range roots {
		got = append(got, r.Path+map[bool]string{true: "/r", false: "/1"}[r.Recursive])
	}
	// The configuration folder comes first (it always has a place) and is not
	// recursive, so a site below it is still its own folder.
	if strings.Join(got, ",") != sep+"cfg/1,"+a+"/r,"+c+"/r,"+sep+"cfg"+sep+"site/r" {
		t.Fatalf("roots %q", got)
	}
}

// The engine watches the sites IIS names besides the policy's own folders,
// reports them with source "iis", and follows a site added later.
func TestFimWatchesTheIISSitesItReads(t *testing.T) {
	h := newFimHarness(t)
	cfgDir := filepath.Join(h.dir, "inetsrv-config")
	site := filepath.Join(t.TempDir(), "site1")
	for _, d := range []string{cfgDir, site} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	writeConfig := func(sites ...string) {
		var b strings.Builder
		b.WriteString("<configuration><system.applicationHost><sites>")
		for _, s := range sites {
			b.WriteString(`<site><application><virtualDirectory physicalPath="` + filepath.Join(filepath.Dir(site), s) + `"/></application></site>`)
		}
		b.WriteString("</sites></system.applicationHost></configuration>")
		if err := os.WriteFile(filepath.Join(cfgDir, "applicationHost.config"), []byte(b.String()), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	writeConfig("site1")
	h.anyRoot = true
	h.e.IISConfigDir = func() string { return cfgDir }
	h.cfg.IISSites = true
	if err := os.WriteFile(filepath.Join(site, "default.aspx"), []byte("<% %>"), 0o644); err != nil {
		t.Fatal(err)
	}
	equal(t, h.cycle()) // baseline of every folder, silent
	iis := h.lastStatus["iis"].(map[string]any)
	if iis["state"] != "ok" || iis["sites"] != 1 {
		t.Fatalf("iis status: %+v", iis)
	}
	sources := map[string]string{}
	for _, r := range h.lastStatus["roots"].([]fimRoot) {
		sources[r.Path] = r.Source
	}
	// The configuration folder is inside the policy's folder (h.dir), so it is
	// not added again; the site outside it is.
	if sources[site] != "iis" || len(sources) != 2 || sources[h.dir] != "" {
		t.Fatalf("roots: %+v", sources)
	}

	if err := os.WriteFile(filepath.Join(site, "shell.aspx"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	h.w.paths = append(h.w.paths, filepath.Join(site, "shell.aspx"))
	equal(t, h.cycle(), "created "+filepath.Join(site, "shell.aspx"))
	if root := h.lastEvents.Events[0].Data["root"]; root != site {
		t.Fatalf("root %v", root)
	}

	// A site added in IIS is watched from the next read (silently baselined).
	site2 := filepath.Join(filepath.Dir(site), "site2")
	if err := os.MkdirAll(site2, 0o755); err != nil {
		t.Fatal(err)
	}
	writeConfig("site1", "site2")
	h.e.iis.readAt = time.Time{}
	h.cycle()
	found := false
	for _, r := range h.lastStatus["roots"].([]fimRoot) {
		found = found || (r.Path == site2 && r.Source == "iis")
	}
	if !found {
		t.Fatalf("site2 not watched: %+v", h.lastStatus["roots"])
	}

	// No IIS on the host: said so, the policy's own folders keep working.
	h.e.IISConfigDir = func() string { return filepath.Join(h.dir, "absent") }
	h.e.iis = nil
	h.cycle()
	if st := h.lastStatus["iis"].(map[string]any)["state"]; st != "not_installed" {
		t.Fatalf("iis state %v", st)
	}
	// Larger than 8 MiB, or not well-formed: an error, and no IIS folder.
	h.e.IISConfigDir = func() string { return cfgDir }
	big := make([]byte, fimIISMaxConfigBytes+1)
	for _, body := range [][]byte{big, []byte("<configuration><sites>")} {
		if err := os.WriteFile(filepath.Join(cfgDir, "applicationHost.config"), body, 0o644); err != nil {
			t.Fatal(err)
		}
		h.e.iis = nil
		h.cycle()
		if st := h.lastStatus["iis"].(map[string]any); st["state"] != "error" || st["sites"] != 0 {
			t.Fatalf("iis status %+v", st)
		}
		for _, r := range h.lastStatus["roots"].([]fimRoot) {
			if r.Source == "iis" {
				t.Fatalf("an IIS folder from a refused configuration: %+v", r)
			}
		}
	}

	// Off: no IIS block, no IIS folders.
	h.cfg.IISSites = false
	h.cycle()
	if _, ok := h.lastStatus["iis"]; ok {
		t.Fatal("iis status while off")
	}
}

// Many sites: the configuration folder keeps its place, and the sites beyond
// the 20 folders are counted, not listed.
func TestFimIISSitesBeyondTheLimitAreCounted(t *testing.T) {
	h := newFimHarness(t)
	h.anyRoot = true
	base := t.TempDir()
	cfgDir := filepath.Join(base, "config")
	var b strings.Builder
	b.WriteString("<configuration>")
	for i := 0; i < 25; i++ {
		d := filepath.Join(base, "site"+strings.Repeat("x", i))
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
		b.WriteString(`<virtualDirectory physicalPath="` + d + `"/>`)
	}
	b.WriteString(`<virtualDirectory physicalPath="%USERPROFILE%\\x"/><virtualDirectory physicalPath="relative"/></configuration>`)
	if err := os.MkdirAll(cfgDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cfgDir, "applicationHost.config"), []byte(b.String()), 0o644); err != nil {
		t.Fatal(err)
	}
	h.e.IISConfigDir = func() string { return cfgDir }
	h.cfg.IISSites = true
	h.cycle()
	roots := h.lastStatus["roots"].([]fimRoot)
	hasConfig := false
	for _, r := range roots {
		hasConfig = hasConfig || r.Path == cfgDir
		if r.State == "refused" {
			t.Fatalf("an IIS site over the limit is listed: %+v", r)
		}
	}
	st := h.lastStatus["iis"].(map[string]any)
	sk := st["skipped"].(iisSkipped)
	// 20 folders: the policy's own, the configuration folder, 18 sites; 7 over.
	if len(roots) != 20 || !hasConfig || sk.Limit != 7 || sk.Variable != 1 || sk.NotLocal != 1 || st["skipped_total"] != 9 {
		t.Fatalf("roots %d config %v skipped %+v", len(roots), hasConfig, st)
	}
}

func TestIISOnlyMissingServerReportsEmptyRootList(t *testing.T) {
	h := newFimHarness(t)
	h.e.IISConfigDir = func() string { return filepath.Join(h.dir, "no-iis") }
	h.cfg.IISSites = true
	h.cfg.Paths = nil
	equal(t, h.cycle())
	roots, ok := h.lastStatus["roots"].([]fimRoot)
	if !ok || roots == nil || len(roots) != 0 || h.lastStatus["iis"].(map[string]any)["state"] != "not_installed" {
		t.Fatalf("need an empty JSON array when IIS is absent: %#v", h.lastStatus)
	}
}
