# Interface alert targets

An interface rule (any rule whose conditions are interface metrics, such as
Interface down) covers an interface only when every part of its scope matches:

1. **Device scope** (Scope step): all devices, one device, a device group
   (members of subgroups included), a device type, a location or a tag, and
   optionally a template.
2. **Interface targets** (Trigger step, `alert_rules.interface_scope`,
   migrate-217): devices, device groups, individual interfaces and interface
   tags. Within a field any selected value matches; every field you use must
   match. The targets narrow the device scope, they never widen it.
3. **Port mode** (`interface_scope.port_mode`, migrate-219): the discovered
   switchport mode.
   * `trunk` — only ports discovered as trunks.
   * `not_access` ("Exclude access ports") — every port except those
     discovered as access ports. A port whose mode is unknown stays covered.
   * `access` — only ports discovered as access ports.
4. **Interface filter** (`target`): a name/description/alias substring or an
   ifIndex.
5. **Interface role** (`if_role`): the operator's role on the interface, else
   the one the device's template gives it. *Any role* means no role filter.

Admin-down ports and ports never seen up have no oper-status evidence, so they
never raise Interface down, whichever filter selects them.

## Discovered port mode

The Device Tracker collection (devices with Device Tracker enabled) records the
mode per port in `udt_port_state.port_mode` (`trunk`, `access` or NULL for
unknown) with `port_mode_source` and `port_mode_at`:

* Cisco: the configured `vlanTrunkPortDynamicState` (on / onNoNegotiate =
  trunk, off = access), else for negotiating ports the operational
  `vlanTrunkPortDynamicStatus` while the port is up.
* Everything else: Q-BRIDGE-MIB `dot1qVlanCurrentTable`. A port that egresses a
  VLAN it does not send untagged is a trunk; a port in exactly one VLAN,
  untagged, is an access port; anything else stays unknown.

A port that is not oper-up keeps the mode it had (switches report a failed
trunk as "not trunking"), so a trunk-only rule keeps covering a trunk while it
is down. Only an up port the switch no longer classifies becomes unknown.
Devices without Device Tracker collection report every port as unknown.

## Match preview

`POST /alert-rules/interface-preview` (read only, limited to the caller's
visibility scope) takes the draft's metrics, device scope, interface targets,
filter and role and answers with the matched interface and device counts, the
port mode breakdown of the interfaces the other filters match, and the matched
devices that cannot be judged right now:

| Gap | Meaning |
| --- | --- |
| In maintenance | Manual maintenance or a window in force: not evaluated. |
| Rule turned off for this device | An `alert_rule_exclusions` row (existing rules). |
| Device down | Link changes cannot be seen while the device does not answer. |
| Polled by an offline remote sensor | The owning sensor is offline. |
| Behind a failed dependency | Alerts are held (`topology_dependencies`). |
| SNMP polls failing | `device_snmp_poll_state.failing_since` while ping answers. |
| SNMP: no data | No interface data for 15 minutes (or 3 poll intervals). |
| No interfaces discovered | SNMP is on but no interface was ever collected: "Interface up/down transitions cannot be verified until interface telemetry is available." |
| SNMP not enabled | A ping-only device: its interfaces are never collected until SNMP is enabled. |
| No interface matches the filters | A device chosen explicitly whose interfaces the filters leave out. |

These devices stay in the rule; the preview only says that interface changes on
them cannot be verified until telemetry returns.

Every device in the device scope is listed, not only those with a matching
interface, so "outside the scope" and "inside the scope with nothing to watch"
look different. The headline then reads, for example, "Matches 24 interfaces ·
2 devices in scope · 1 with matching interfaces · 1 with no discovered
interfaces". A device whose interfaces exist but are left out by choice gets a
note, not a warning: *No interface matches the filters* (port mode, filter,
role), *All interfaces set to not monitored*, or *Managed by its controller*.
Interface targets that select devices (Devices, Device groups) bring their
devices into the list; Individual interfaces and Interface tags select
interfaces, so a device none of whose interfaces they pick is not listed. The preview uses the
evaluator's own tests (`network_alert_service._device_in_scope`,
`selected_ports`, `interface_selected`), so what it counts is what the
evaluator covers.

## Review step

The Review step shows what the rule applies, not only its free-text
description: device scope (with the group name), interface targets including
the port mode, interface filter, interface role (*Any role* when none), timers
and the live match count with its gaps.
