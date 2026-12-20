//go:build !linux

package selfupdate

import "fmt"

func ManagedLinux() bool                       { return false }
func ConfirmHeartbeat(string)                  {}
func FinishLinuxUpdate([]string, string) error { return fmt.Errorf("Linux updates unavailable") }
