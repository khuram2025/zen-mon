//go:build windows

package collectors

import (
	"context"
	"errors"
	"fmt"
	"runtime"
	"sort"
	"strings"
	"time"

	ole "github.com/go-ole/go-ole"
	"github.com/go-ole/go-ole/oleutil"
	"github.com/yusufpapurcu/wmi"
	"golang.org/x/sys/windows/registry"
)

type win32QFE struct {
	HotFixID    string
	Description string
	InstalledOn string
	InstalledBy string
}

const (
	cbsKey            = `SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing`
	wuAutoUpdateKey   = `SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update`
	sessionManagerKey = `SYSTEM\CurrentControlSet\Control\Session Manager`
)

// collectUpdates: installed updates (Win32_QuickFixEngineering, titles from
// the update entries of Programs and Features), restart indicators and the
// Windows Update client's last successful search and installation.
func collectUpdates(ctx context.Context) (map[string]any, error) {
	var qfe []win32QFE
	err := withTimeout(ctx, 60*time.Second, func() error {
		return wmi.Query("SELECT HotFixID, Description, InstalledOn, InstalledBy FROM Win32_QuickFixEngineering", &qfe)
	})
	if err != nil {
		return nil, fmt.Errorf("installed updates: %w", err)
	}
	titles := updateTitles()
	seen := map[string]bool{}
	items := make([]map[string]any, 0, len(qfe))
	complete := true
	for _, q := range qfe {
		id := strings.TrimSpace(q.HotFixID)
		kb := normalizeKB(id)
		key := strings.ToLower(id)
		if id == "" || seen[key] {
			continue
		}
		seen[key] = true
		if len(items) >= maxInstalledUpdates {
			complete = false
			break
		}
		item := map[string]any{
			"kb":           truncateUTF8(firstNonEmpty(kb, id), 64),
			"description":  truncateUTF8(strings.TrimSpace(q.Description), 128),
			"installed_by": truncateUTF8(strings.TrimSpace(q.InstalledBy), 128),
		}
		if d := parseQFEDate(q.InstalledOn); d != "" {
			item["installed_on"] = d
		}
		if t := titles[kb]; t != "" {
			item["title"] = truncateUTF8(t, 256)
		}
		items = append(items, item)
	}
	sort.SliceStable(items, func(i, j int) bool { return items[i]["kb"].(string) < items[j]["kb"].(string) })
	out := map[string]any{"items": items, "complete": complete}
	reasons, known := restartReasons()
	if known {
		out["pending_restart"] = len(reasons) > 0
	} else {
		out["pending_restart"] = nil
	}
	out["pending_reasons"] = reasons
	search, install := updateClientDates(ctx)
	out["last_search_success"] = nullableTime(search)
	out["last_install_success"] = nullableTime(install)
	return out, nil
}

func firstNonEmpty(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

func nullableTime(t time.Time) any {
	if t.IsZero() {
		return nil
	}
	return t.UTC().Format(time.RFC3339)
}

// updateTitles maps KB numbers to the names of update entries in Programs
// and Features (older Windows and some products list them there).
func updateTitles() map[string]string {
	out := map[string]string{}
	for _, root := range uninstallRoots {
		parent, err := registry.OpenKey(root.key, root.path, registry.ENUMERATE_SUB_KEYS)
		if err != nil {
			continue
		}
		names, _ := parent.ReadSubKeyNames(-1)
		parent.Close()
		for _, sub := range names {
			k, err := registry.OpenKey(root.key, root.path+`\`+sub, registry.QUERY_VALUE)
			if err != nil {
				continue
			}
			name, _, _ := k.GetStringValue("DisplayName")
			kind, _, _ := k.GetStringValue("ReleaseType")
			k.Close()
			switch kind {
			case "Update", "Hotfix", "Security Update":
				if kb := normalizeKB(name + " " + sub); kb != "" && out[kb] == "" {
					out[kb] = strings.TrimSpace(name)
				}
			}
		}
	}
	return out
}

// restartReasons reads the three standard restart indicators. known is
// false only when none of them could be read at all.
func restartReasons() ([]string, bool) {
	reasons := []string{}
	known := false
	if exists, ok := keyExists(cbsKey + `\RebootPending`); ok {
		known = true
		if exists {
			reasons = append(reasons, "component_servicing")
		}
	}
	if exists, ok := keyExists(wuAutoUpdateKey + `\RebootRequired`); ok {
		known = true
		if exists {
			reasons = append(reasons, "windows_update")
		}
	}
	if k, err := registry.OpenKey(registry.LOCAL_MACHINE, sessionManagerKey, registry.QUERY_VALUE); err == nil {
		known = true
		if v, _, err := k.GetStringsValue("PendingFileRenameOperations"); err == nil && len(v) > 0 {
			reasons = append(reasons, "file_rename")
		}
		k.Close()
	}
	return reasons, known
}

// keyExists: (exists, readable). A missing key is a definite "no".
func keyExists(path string) (bool, bool) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, path, registry.QUERY_VALUE)
	if err == nil {
		k.Close()
		return true, true
	}
	if errors.Is(err, registry.ErrNotExist) {
		return false, true
	}
	return false, false
}

// updateClientDates: the Windows Update client's last successful search and
// installation (Microsoft.Update.AutoUpdate), else the legacy registry
// values; zero when neither answers.
func updateClientDates(ctx context.Context) (time.Time, time.Time) {
	var search, install time.Time
	_ = withTimeout(ctx, 20*time.Second, func() error {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		if err := ole.CoInitializeEx(0, ole.COINIT_MULTITHREADED); err != nil {
			var oleErr *ole.OleError
			if !errors.As(err, &oleErr) || oleErr.Code() != 1 { // S_FALSE: already initialised
				return err
			}
		}
		defer ole.CoUninitialize()
		unknown, err := oleutil.CreateObject("Microsoft.Update.AutoUpdate")
		if err != nil {
			return err
		}
		defer unknown.Release()
		au, err := unknown.QueryInterface(ole.IID_IDispatch)
		if err != nil {
			return err
		}
		defer au.Release()
		results, err := oleutil.GetProperty(au, "Results")
		if err != nil {
			return err
		}
		defer results.Clear()
		rd := results.ToIDispatch()
		search = variantTime(rd, "LastSearchSuccessDate")
		install = variantTime(rd, "LastInstallationSuccessDate")
		return nil
	})
	if search.IsZero() {
		search = registryTime(wuAutoUpdateKey + `\Results\Detect`)
	}
	if install.IsZero() {
		install = registryTime(wuAutoUpdateKey + `\Results\Install`)
	}
	return search, install
}

func variantTime(d *ole.IDispatch, name string) time.Time {
	if d == nil {
		return time.Time{}
	}
	v, err := oleutil.GetProperty(d, name)
	if err != nil {
		return time.Time{}
	}
	defer v.Clear()
	if t, ok := v.Value().(time.Time); ok && t.Year() > 1995 {
		return t.UTC()
	}
	return time.Time{}
}

func registryTime(path string) time.Time {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, path, registry.QUERY_VALUE)
	if err != nil {
		return time.Time{}
	}
	defer k.Close()
	s, _, err := k.GetStringValue("LastSuccessTime")
	if err != nil {
		return time.Time{}
	}
	t, err := time.Parse("2006-01-02 15:04:05", strings.TrimSpace(s))
	if err != nil {
		return time.Time{}
	}
	return t.UTC()
}

// readUpdateSignal: a cheap fingerprint that changes when updates are
// installed or a restart becomes due (servicing package key time, the two
// restart keys, the legacy install time).
func readUpdateSignal() string {
	parts := []string{}
	if k, err := registry.OpenKey(registry.LOCAL_MACHINE, cbsKey+`\Packages`, registry.QUERY_VALUE); err == nil {
		if st, err := k.Stat(); err == nil {
			parts = append(parts, st.ModTime().UTC().Format(time.RFC3339Nano))
		}
		k.Close()
	}
	for _, p := range []string{cbsKey + `\RebootPending`, wuAutoUpdateKey + `\RebootRequired`} {
		exists, _ := keyExists(p)
		parts = append(parts, fmt.Sprint(exists))
	}
	parts = append(parts, registryTime(wuAutoUpdateKey+`\Results\Install`).Format(time.RFC3339))
	return strings.Join(parts, "|")
}

// withTimeout runs fn in its own goroutine and gives up after d (the
// goroutine finishes on its own; COM and WMI calls cannot be cancelled).
func withTimeout(ctx context.Context, d time.Duration, fn func() error) error {
	done := make(chan error, 1)
	go func() { done <- fn() }()
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case err := <-done:
		return err
	case <-t.C:
		return errors.New("timed out")
	case <-ctx.Done():
		return ctx.Err()
	}
}

// collectScheduledTasks walks the Task Scheduler folders (hidden tasks
// included) through Schedule.Service. Actions are reported by executable
// only, never their arguments.
func collectScheduledTasks(ctx context.Context) (map[string]any, error) {
	var items []map[string]any
	complete := true
	err := withTimeout(ctx, 60*time.Second, func() error {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		if err := ole.CoInitializeEx(0, ole.COINIT_MULTITHREADED); err != nil {
			var oleErr *ole.OleError
			if !errors.As(err, &oleErr) || oleErr.Code() != 1 {
				return err
			}
		}
		defer ole.CoUninitialize()
		unknown, err := oleutil.CreateObject("Schedule.Service")
		if err != nil {
			return err
		}
		defer unknown.Release()
		svc, err := unknown.QueryInterface(ole.IID_IDispatch)
		if err != nil {
			return err
		}
		defer svc.Release()
		if _, err := oleutil.CallMethod(svc, "Connect"); err != nil {
			return err
		}
		root, err := oleutil.CallMethod(svc, "GetFolder", `\`)
		if err != nil {
			return err
		}
		defer root.Clear()
		complete = walkTaskFolder(root.ToIDispatch(), 0, &items)
		return nil
	})
	if err != nil {
		return nil, fmt.Errorf("scheduled tasks: %w", err)
	}
	sort.SliceStable(items, func(i, j int) bool {
		return strings.ToLower(items[i]["path"].(string)) < strings.ToLower(items[j]["path"].(string))
	})
	return map[string]any{"items": items, "complete": complete}, nil
}

const taskEnumHidden = 1

func walkTaskFolder(folder *ole.IDispatch, depth int, items *[]map[string]any) bool {
	if folder == nil || depth > 16 {
		return false
	}
	complete := true
	if tasks, err := oleutil.CallMethod(folder, "GetTasks", taskEnumHidden); err == nil {
		td := tasks.ToIDispatch()
		for i := 1; i <= countOf(td); i++ {
			if len(*items) >= maxScheduledTasks {
				tasks.Clear()
				return false
			}
			t, err := oleutil.GetProperty(td, "Item", i)
			if err != nil {
				complete = false
				continue
			}
			if item := readTask(t.ToIDispatch()); item != nil {
				*items = append(*items, item)
			}
			t.Clear()
		}
		tasks.Clear()
	} else {
		complete = false
	}
	if folders, err := oleutil.CallMethod(folder, "GetFolders", 0); err == nil {
		fd := folders.ToIDispatch()
		for i := 1; i <= countOf(fd); i++ {
			f, err := oleutil.GetProperty(fd, "Item", i)
			if err != nil {
				complete = false
				continue
			}
			if !walkTaskFolder(f.ToIDispatch(), depth+1, items) {
				complete = false
			}
			f.Clear()
			if len(*items) >= maxScheduledTasks {
				break
			}
		}
		folders.Clear()
	} else {
		complete = false
	}
	return complete
}

func countOf(d *ole.IDispatch) int {
	if d == nil {
		return 0
	}
	v, err := oleutil.GetProperty(d, "Count")
	if err != nil {
		return 0
	}
	defer v.Clear()
	n, _ := v.Value().(int32)
	return int(n)
}

func propString(d *ole.IDispatch, name string) string {
	if d == nil {
		return ""
	}
	v, err := oleutil.GetProperty(d, name)
	if err != nil {
		return ""
	}
	defer v.Clear()
	s, _ := v.Value().(string)
	return strings.TrimSpace(s)
}

func propBool(d *ole.IDispatch, name string) any {
	if d == nil {
		return nil
	}
	v, err := oleutil.GetProperty(d, name)
	if err != nil {
		return nil
	}
	defer v.Clear()
	if b, ok := v.Value().(bool); ok {
		return b
	}
	return nil
}

func propDispatch(d *ole.IDispatch, name string) (*ole.IDispatch, func()) {
	if d == nil {
		return nil, func() {}
	}
	v, err := oleutil.GetProperty(d, name)
	if err != nil {
		return nil, func() {}
	}
	return v.ToIDispatch(), func() { v.Clear() }
}

var taskStates = map[int32]string{0: "unknown", 1: "disabled", 2: "queued", 3: "ready", 4: "running"}

func readTask(t *ole.IDispatch) map[string]any {
	path := propString(t, "Path")
	if t == nil || path == "" {
		return nil
	}
	item := map[string]any{"path": truncateUTF8(path, 512), "enabled": propBool(t, "Enabled")}
	if v, err := oleutil.GetProperty(t, "State"); err == nil {
		if n, ok := v.Value().(int32); ok {
			item["state"] = taskStates[n]
		}
		v.Clear()
	}
	item["last_run"] = nullableTime(variantTime(t, "LastRunTime"))
	item["next_run"] = nullableTime(variantTime(t, "NextRunTime"))
	def, release := propDispatch(t, "Definition")
	defer release()
	reg, releaseReg := propDispatch(def, "RegistrationInfo")
	item["author"] = truncateUTF8(propString(reg, "Author"), 256)
	releaseReg()
	principal, releasePrincipal := propDispatch(def, "Principal")
	item["run_as"] = truncateUTF8(propString(principal, "UserId"), 256)
	releasePrincipal()
	settings, releaseSettings := propDispatch(def, "Settings")
	item["hidden"] = propBool(settings, "Hidden")
	releaseSettings()
	images := []string{}
	actions, releaseActions := propDispatch(def, "Actions")
	for i := 1; i <= countOf(actions) && len(images) < maxTaskImages; i++ {
		a, err := oleutil.GetProperty(actions, "Item", i)
		if err != nil {
			continue
		}
		ad := a.ToIDispatch()
		if tv, err := oleutil.GetProperty(ad, "Type"); err == nil {
			if n, ok := tv.Value().(int32); ok && n == 0 { // TASK_ACTION_EXEC
				if p := propString(ad, "Path"); p != "" {
					images = append(images, truncateUTF8(p, 512))
				}
			}
			tv.Clear()
		}
		a.Clear()
	}
	releaseActions()
	item["images"] = images
	return item
}
