package snmp

import (
	"reflect"
	"testing"
)

func TestPortListPortsMostSignificantBitIsPortOne(t *testing.T) {
	got := portListPorts([]byte{0x80, 0x01, 0x00, 0x41})
	want := []int{1, 16, 26, 32}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("portListPorts = %v, want %v", got, want)
	}
	if len(portListPorts(nil)) != 0 {
		t.Fatal("an empty PortList has no ports")
	}
}

// Bridge ports 1-4 map to ifIndexes 101-104; port 5 has no ifIndex.
func TestQBridgePortModes(t *testing.T) {
	portToIf := map[int]int{1: 101, 2: 102, 3: 103, 4: 104}
	egress := map[int][]byte{
		10: {0xF8}, // ports 1-5
		20: {0x60}, // ports 2,3
		30: {0x10}, // port 4
	}
	untagged := map[int][]byte{
		10: {0x98}, // ports 1,4,5 untagged in VLAN 10; 2,3 tagged
		20: {0x20}, // port 3 untagged in VLAN 20; port 2 tagged
		30: {0x10}, // port 4 untagged in VLAN 30 too
	}
	got := qbridgePortModes(egress, untagged, portToIf)
	want := map[int]PortMode{
		101: {PortModeAccess, PortModeSourceQBridge}, // one VLAN, untagged
		102: {PortModeTrunk, PortModeSourceQBridge},  // tagged in 10 and 20
		103: {PortModeTrunk, PortModeSourceQBridge},  // tagged in 10, native 20
		// 104: untagged in two VLANs -> unknown, never guessed
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("qbridgePortModes = %v, want %v", got, want)
	}
}

func TestQBridgeWithoutUntaggedListIsNotAllTrunk(t *testing.T) {
	// collectPortModes drops egress when the untagged walk fails; an empty
	// input must classify nothing.
	if got := qbridgePortModes(map[int][]byte{}, nil, map[int]int{1: 1}); len(got) != 0 {
		t.Fatalf("got %v", got)
	}
}

func TestCiscoStatusWinsOverQBridge(t *testing.T) {
	up := map[int]bool{101: true, 102: true, 103: true}
	cisco := ciscoPortModes(nil, map[int]int{101: 1, 102: 2, 103: 5, 0: 1}, up)
	q := map[int]PortMode{101: {PortModeAccess, PortModeSourceQBridge}, 104: {PortModeTrunk, PortModeSourceQBridge}}
	got := mergePortModes(cisco, q)
	want := map[int]PortMode{
		101: {PortModeTrunk, PortModeSourceCisco},
		102: {PortModeAccess, PortModeSourceCisco},
		104: {PortModeTrunk, PortModeSourceQBridge},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("merge = %v, want %v", got, want)
	}
}

// A configured trunk that is down reports "not trunking": the configured
// state decides, and a negotiating down port gives no evidence at all.
func TestCiscoDownTrunkStaysTrunk(t *testing.T) {
	state := map[int]int{1: 1, 2: 2, 3: 3, 4: 4, 5: 5}
	status := map[int]int{1: 2, 2: 2, 3: 2, 4: 1, 5: 2}
	got := ciscoPortModes(state, status, map[int]bool{})
	want := map[int]PortMode{
		1: {PortModeTrunk, PortModeSourceCisco},  // on
		2: {PortModeAccess, PortModeSourceCisco}, // off
		// 3: desirable, down, not trunking -> unknown (store keeps the old mode)
		4: {PortModeTrunk, PortModeSourceCisco}, // auto, trunking
		5: {PortModeTrunk, PortModeSourceCisco}, // onNoNegotiate
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("ciscoPortModes = %v, want %v", got, want)
	}
}
