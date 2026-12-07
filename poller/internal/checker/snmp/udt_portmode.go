package snmp

import (
	g "github.com/gosnmp/gosnmp"
)

// Switchport mode discovery (docs/interface-alert-targets.md).
//
// A port is "trunk" when it carries tagged VLANs and "access" when it carries
// exactly one VLAN untagged. Evidence, strongest first:
//
//  1. Cisco CISCO-VTP-MIB: the configured vlanTrunkPortDynamicState (on /
//     onNoNegotiate = trunk, off = access), else for negotiating ports the
//     operational vlanTrunkPortDynamicStatus (1 trunking, 2 not trunking).
//     A port that is not oper-up reports "not trunking" whatever its
//     configuration, so that answer counts only while the port is up.
//  2. Q-BRIDGE-MIB dot1qVlanCurrentTable (RFC 4363): per VLAN the egress and
//     untagged port bitmaps. A port egressing a VLAN it does not send
//     untagged is tagged in it: trunk. A port in exactly one VLAN, untagged:
//     access. Anything else (untagged in several VLANs, no membership) is
//     left unknown rather than guessed.
//
// Ports with no evidence are absent from the result: unknown, never access.
// The store keeps a port's previous mode while the port is not oper-up
// (UdtData.OperUp), so a failed trunk never drops out of a trunk-only rule.

const (
	PortModeTrunk  = "trunk"
	PortModeAccess = "access"

	PortModeSourceCisco   = "cisco_vtp"
	PortModeSourceQBridge = "qbridge"
)

// PortMode is one port's discovered switchport mode and where it came from.
type PortMode struct {
	Mode   string
	Source string
}

const (
	OIDDot1qVlanCurrentEgressPorts   = "1.3.6.1.2.1.17.7.1.4.2.1.4"    // index: timeMark.vlan -> PortList
	OIDDot1qVlanCurrentUntaggedPorts = "1.3.6.1.2.1.17.7.1.4.2.1.5"    // index: timeMark.vlan -> PortList
	OIDVlanTrunkPortDynamicState     = "1.3.6.1.4.1.9.9.46.1.6.1.1.13" // index: ifIndex -> 1 on .. 5 onNoNegotiate
)

// portListPorts returns the bridge ports set in an RFC 4363 PortList: the
// most significant bit of the first octet is port 1.
func portListPorts(list []byte) []int {
	var out []int
	for i, b := range list {
		if b == 0 {
			continue
		}
		for bit := 0; bit < 8; bit++ {
			if b&(0x80>>bit) != 0 {
				out = append(out, i*8+bit+1)
			}
		}
	}
	return out
}

// qbridgePortModes derives modes from per-VLAN egress and untagged
// PortLists (keyed by VLAN id), mapping bridge ports to ifIndexes.
func qbridgePortModes(egress, untagged map[int][]byte, portToIf map[int]int) map[int]PortMode {
	tagged := make(map[int]bool)
	untaggedIn := make(map[int]int) // ifIndex -> number of VLANs sent untagged
	member := make(map[int]bool)
	ifOf := func(bport int) int {
		if ifIdx, ok := portToIf[bport]; ok && ifIdx > 0 {
			return ifIdx
		}
		return 0
	}
	for vlan, list := range egress {
		plain := make(map[int]bool)
		for _, bp := range portListPorts(untagged[vlan]) {
			plain[bp] = true
		}
		for _, bp := range portListPorts(list) {
			ifIdx := ifOf(bp)
			if ifIdx == 0 {
				continue
			}
			member[ifIdx] = true
			if plain[bp] {
				untaggedIn[ifIdx]++
			} else {
				tagged[ifIdx] = true
			}
		}
	}
	out := make(map[int]PortMode)
	for ifIdx := range member {
		switch {
		case tagged[ifIdx]:
			out[ifIdx] = PortMode{PortModeTrunk, PortModeSourceQBridge}
		case untaggedIn[ifIdx] == 1:
			out[ifIdx] = PortMode{PortModeAccess, PortModeSourceQBridge}
		}
	}
	return out
}

// ciscoPortModes reads vlanTrunkPortDynamicState (configured) and
// vlanTrunkPortDynamicStatus (operational) keyed by ifIndex.
func ciscoPortModes(state, status map[int]int, operUp map[int]bool) map[int]PortMode {
	out := make(map[int]PortMode)
	seen := make(map[int]bool, len(state)+len(status))
	for k := range state {
		seen[k] = true
	}
	for k := range status {
		seen[k] = true
	}
	for ifIdx := range seen {
		if ifIdx <= 0 {
			continue
		}
		switch state[ifIdx] {
		case 1, 5: // on, onNoNegotiate
			out[ifIdx] = PortMode{PortModeTrunk, PortModeSourceCisco}
			continue
		case 2: // off
			out[ifIdx] = PortMode{PortModeAccess, PortModeSourceCisco}
			continue
		}
		switch status[ifIdx] {
		case 1:
			out[ifIdx] = PortMode{PortModeTrunk, PortModeSourceCisco}
		case 2:
			if operUp[ifIdx] {
				out[ifIdx] = PortMode{PortModeAccess, PortModeSourceCisco}
			}
		}
	}
	return out
}

// mergePortModes lets the vendor's own answer win over the derived one.
func mergePortModes(cisco, qbridge map[int]PortMode) map[int]PortMode {
	out := make(map[int]PortMode, len(cisco)+len(qbridge))
	for k, v := range qbridge {
		out[k] = v
	}
	for k, v := range cisco {
		out[k] = v
	}
	return out
}

// collectPortModes walks the trunk/VLAN membership tables. ok is false when
// no table answered, so the store keeps the previous modes instead of
// clearing them on a timeout.
func (c *Collector) collectPortModes(s *g.GoSNMP, portToIf map[int]int, isCisco bool, operUp map[int]bool) (map[int]PortMode, bool) {
	ok := false
	state := make(map[int]int)
	status := make(map[int]int)
	if isCisco {
		if pdus, err := s.BulkWalkAll(OIDVlanTrunkPortDynamicStat); err == nil {
			ok = true
			for _, p := range pdus {
				status[lastIndex(p.Name)] = int(asInt(p))
			}
		}
		if pdus, err := s.BulkWalkAll(OIDVlanTrunkPortDynamicState); err == nil {
			for _, p := range pdus {
				state[lastIndex(p.Name)] = int(asInt(p))
			}
		}
	}
	egress := make(map[int][]byte)
	untagged := make(map[int][]byte)
	if pdus, err := s.BulkWalkAll(OIDDot1qVlanCurrentEgressPorts); err == nil {
		ok = true
		for _, p := range pdus {
			if b, isBytes := p.Value.([]byte); isBytes {
				egress[lastIndex(p.Name)] = b
			}
		}
		if len(egress) > 0 {
			if pdus, err := s.BulkWalkAll(OIDDot1qVlanCurrentUntaggedPorts); err == nil {
				for _, p := range pdus {
					if b, isBytes := p.Value.([]byte); isBytes {
						untagged[lastIndex(p.Name)] = b
					}
				}
			} else {
				// Without the untagged lists every member would look tagged.
				egress = map[int][]byte{}
			}
		}
	}
	return mergePortModes(ciscoPortModes(state, status, operUp), qbridgePortModes(egress, untagged, portToIf)), ok
}
