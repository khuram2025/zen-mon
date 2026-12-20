package agent

import (
	goruntime "runtime"

	"zenplus-agent/internal/collectors"
)

// systemdServicesCapability tells the controller this agent reads systemd
// services (Linux). The controller then turns service collection on for it
// unless the policy's feature flags say otherwise; older Linux agents, which
// could only report an error, never receive that default.
const systemdServicesCapability = "systemd_services_v1"

// processExecCapability tells the controller this agent can keep the process
// execution record (Security 4688/4689, Sysmon 1/5). Windows only; the
// controller sends the record's policy only to agents announcing it.
const processExecCapability = "process_exec_v1"

func platformCapabilities(goos string) []string {
	switch goos {
	case "linux":
		return []string{systemdServicesCapability, "linux_self_update_v1"}
	case "windows":
		return []string{processExecCapability, collectors.FileCheckCapability, collectors.FileCheckV2Capability, collectors.PatchInventoryCapability,
			collectors.FileIntegrityCapability}
	}
	return nil
}

var hostOS = goruntime.GOOS
