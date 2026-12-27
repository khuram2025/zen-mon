//go:build !linux

package main

import "net"

func accountKernelDrops(_ *net.UDPConn) (func([]byte) uint32, error) {
	return func([]byte) uint32 { return 0 }, nil
}
