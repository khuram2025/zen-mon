//go:build !linux && !windows

package collectors

import "syscall"

func statChangeTime(*syscall.Stat_t) int64 { return 0 }
