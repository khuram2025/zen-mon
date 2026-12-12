//go:build !windows

package collectors

import "context"

func collectUpdates(context.Context) (map[string]any, error)        { return nil, errWindowsOnly }
func collectScheduledTasks(context.Context) (map[string]any, error) { return nil, errWindowsOnly }
func readUpdateSignal() string                                      { return "" }
