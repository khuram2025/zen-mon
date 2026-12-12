package collectors

import (
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Patch and scheduled-task inventory (NemesIIS Phase 3, agent 1.18.0,
// capability patch_inventory_v1; docs/patch-inventory.md). Windows only.
//
// inventory.updates = {
//   "items": [{"kb","title","description","installed_on","installed_by"}],  // <= maxInstalledUpdates
//   "complete": bool,                 // false when the list was cut or could not be read whole
//   "pending_restart": bool|null,     // null when no restart indicator could be read
//   "pending_reasons": ["component_servicing","windows_update","file_rename"],
//   "last_search_success": RFC3339|null, "last_install_success": RFC3339|null,
// }
// inventory.scheduled_tasks = {"items": [{"path","enabled","state","author","run_as","hidden",
//   "images","last_run","next_run"}], "complete": bool}
// Task actions are reported by executable only; arguments are never read.

// PatchInventoryCapability: the agent sends inventory.updates and
// inventory.scheduled_tasks (an agent without it is "not supported").
const PatchInventoryCapability = "patch_inventory_v1"

const (
	maxInstalledUpdates = 2000
	maxScheduledTasks   = 2000
	maxTaskImages       = 8
	updateSignalEvery   = time.Minute
)

var kbRe = regexp.MustCompile(`(?i)\bKB(\d{6,8})\b`)

// normalizeKB returns "KB1234567" or "" when the text names no KB.
func normalizeKB(s string) string {
	m := kbRe.FindStringSubmatch(s)
	if m == nil {
		return ""
	}
	return "KB" + m[1]
}

// parseQFEDate reads Win32_QuickFixEngineering.InstalledOn: "M/D/YYYY"
// (the provider's fixed US order), "YYYY-MM-DD", or a hexadecimal FILETIME
// on some older systems. Anything else is unknown ("").
func parseQFEDate(s string) string {
	s = strings.TrimSpace(s)
	if s == "" {
		return ""
	}
	for _, layout := range []string{"1/2/2006", "01/02/2006", "2006-01-02", "20060102"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC().Format("2006-01-02")
		}
	}
	if len(s) >= 15 && len(s) <= 16 {
		if v, err := strconv.ParseUint(s, 16, 64); err == nil && v > 116444736000000000 {
			t := time.Unix(0, int64(v-116444736000000000)*100).UTC()
			if t.Year() >= 1995 && t.Year() <= 2100 {
				return t.Format("2006-01-02")
			}
		}
	}
	return ""
}

// updateSignal remembers the last reading of the cheap "updates changed"
// signal (servicing package key time, restart-required flags, last install).
var updateSignal = struct {
	sync.Mutex
	last    string
	checked time.Time
}{}

// updatesChangedSince reports whether the update signal moved since the
// previous call (never on the first reading: inventory runs at start anyway).
// Rate-limited to once a minute.
func updatesChangedSince(now time.Time) bool {
	updateSignal.Lock()
	defer updateSignal.Unlock()
	if !updateSignal.checked.IsZero() && now.Sub(updateSignal.checked) < updateSignalEvery {
		return false
	}
	updateSignal.checked = now
	sig := readUpdateSignal()
	if sig == "" {
		return false
	}
	changed := updateSignal.last != "" && sig != updateSignal.last
	updateSignal.last = sig
	return changed
}
