package main

import (
	"encoding/binary"
	"golang.org/x/sys/unix"
	"net"
)

func accountKernelDrops(sock *net.UDPConn) (func([]byte) uint32, error) {
	raw, err := sock.SyscallConn()
	if err != nil {
		return nil, err
	}
	var setErr error
	if err = raw.Control(func(fd uintptr) { setErr = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, unix.SO_RXQ_OVFL, 1) }); err != nil {
		return nil, err
	}
	if setErr != nil {
		return nil, setErr
	}
	var last uint32
	return func(oob []byte) uint32 {
		if len(oob) == 0 {
			return 0
		}
		messages, e := unix.ParseSocketControlMessage(oob)
		if e != nil {
			return 0
		}
		for _, m := range messages {
			if m.Header.Level == unix.SOL_SOCKET && m.Header.Type == unix.SO_RXQ_OVFL && len(m.Data) >= 4 {
				count := binary.NativeEndian.Uint32(m.Data)
				delta := count - last
				last = count
				return delta
			}
		}
		return 0
	}, nil
}
