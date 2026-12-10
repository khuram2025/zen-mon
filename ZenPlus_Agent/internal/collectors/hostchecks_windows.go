//go:build windows

package collectors

import (
	"context"
	"errors"
	"os/exec"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"zenplus-agent/internal/model"
)

var (
	modadvapi32                 = windows.NewLazySystemDLL("advapi32.dll")
	procAuditQuerySystemPolicy  = modadvapi32.NewProc("AuditQuerySystemPolicy")
	procAuditFree               = modadvapi32.NewProc("AuditFree")
	processCreationSubcategory  = windows.GUID{Data1: 0x0CCE922B, Data2: 0x69AE, Data3: 0x11D9, Data4: [8]byte{0xBE, 0xD3, 0x50, 0x50, 0x54, 0x50, 0x30, 0x30}}
	processCreationSubcategoryS = "{0CCE922B-69AE-11D9-BED3-505054503030}"
)

// auditPolicyInformation mirrors AUDIT_POLICY_INFORMATION.
type auditPolicyInformation struct {
	SubCategory windows.GUID
	Auditing    uint32
	Category    windows.GUID
}

const policyAuditEventSuccess = 0x1

// hostPrerequisites reads, never changes, the settings Windows security
// events depend on.
func hostPrerequisites(ctx context.Context) []model.Prerequisite {
	return []model.Prerequisite{
		processCreationAudit(ctx),
		registryFlag(PrereqProcessCommandLine, `SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System\Audit`,
			"ProcessCreationIncludeCmdLine_Enabled", "process creation events (4688) include the command line",
			"process creation events (4688) leave out the command line"),
		sysmonInstalled(),
		registryFlag(PrereqScriptBlockLogging, `SOFTWARE\Policies\Microsoft\Windows\PowerShell\ScriptBlockLogging`,
			"EnableScriptBlockLogging", "PowerShell script block logging (4104) is on",
			"PowerShell script block logging (4104) is off"),
	}
}

func processCreationAudit(ctx context.Context) model.Prerequisite {
	if err := procAuditQuerySystemPolicy.Find(); err == nil {
		var info *auditPolicyInformation
		guid := processCreationSubcategory
		ok, _, callErr := procAuditQuerySystemPolicy.Call(uintptr(unsafe.Pointer(&guid)), 1, uintptr(unsafe.Pointer(&info)))
		if ok != 0 && info != nil {
			auditing := info.Auditing
			procAuditFree.Call(uintptr(unsafe.Pointer(info)))
			if auditing&policyAuditEventSuccess != 0 {
				return prerequisite(PrereqProcessCreationAudit, prereqOK, "Process Creation success auditing is on")
			}
			return prerequisite(PrereqProcessCreationAudit, prereqMissing, "Process Creation auditing is off")
		}
		_ = callErr // fall back to auditpol (it may hold a privilege the API call lacked)
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, "auditpol.exe", "/get", "/subcategory:"+processCreationSubcategoryS, "/r")
	cmd.SysProcAttr = hiddenPowerShellSysProcAttr()
	out, err := cmd.Output()
	if err != nil {
		return prerequisite(PrereqProcessCreationAudit, prereqUnknown, "audit policy could not be read: "+err.Error())
	}
	state, detail := auditpolInclusion(string(out))
	return prerequisite(PrereqProcessCreationAudit, state, detail)
}

func registryFlag(key, path, value, on, off string) model.Prerequisite {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, path, registry.QUERY_VALUE)
	if errors.Is(err, registry.ErrNotExist) {
		return prerequisite(key, prereqMissing, off)
	}
	if err != nil {
		return prerequisite(key, prereqUnknown, "setting could not be read: "+err.Error())
	}
	defer k.Close()
	v, _, err := k.GetIntegerValue(value)
	if errors.Is(err, registry.ErrNotExist) {
		return prerequisite(key, prereqMissing, off)
	}
	if err != nil {
		return prerequisite(key, prereqUnknown, "setting could not be read: "+err.Error())
	}
	if v == 1 {
		return prerequisite(key, prereqOK, on)
	}
	return prerequisite(key, prereqMissing, off)
}

func sysmonInstalled() model.Prerequisite {
	for _, name := range []string{"Sysmon64", "Sysmon"} {
		k, err := registry.OpenKey(registry.LOCAL_MACHINE, `SYSTEM\CurrentControlSet\Services\`+name, registry.QUERY_VALUE)
		if err == nil {
			k.Close()
			return prerequisite(PrereqSysmon, prereqOK, name+" service is installed")
		}
		if !errors.Is(err, registry.ErrNotExist) {
			return prerequisite(PrereqSysmon, prereqUnknown, "service list could not be read: "+err.Error())
		}
	}
	return prerequisite(PrereqSysmon, prereqMissing, "Sysmon is not installed")
}

// hostTimeSource reads the W32Time settings and `w32tm /query /status`.
func hostTimeSource(ctx context.Context) *model.TimeSource {
	kind, server := "", ""
	if k, err := registry.OpenKey(registry.LOCAL_MACHINE, `SYSTEM\CurrentControlSet\Services\W32Time\Parameters`, registry.QUERY_VALUE); err == nil {
		kind, _, _ = k.GetStringValue("Type")
		server, _, _ = k.GetStringValue("NtpServer")
		k.Close()
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, "w32tm.exe", "/query", "/status")
	cmd.SysProcAttr = hiddenPowerShellSysProcAttr()
	out, err := cmd.Output()
	ts := windowsTimeSource(kind, server, parseW32tmStatus(string(out)), time.Local)
	if err != nil && ts.Synchronized == nil {
		ts.Detail = "time service status could not be read: " + err.Error()
	}
	return ts
}
