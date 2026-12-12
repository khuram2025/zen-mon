//go:build linux

package collectors

import "syscall"

func statChangeTime(st *syscall.Stat_t) int64 { return st.Ctim.Nano() }
