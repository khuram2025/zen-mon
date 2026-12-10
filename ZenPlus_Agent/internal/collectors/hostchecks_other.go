//go:build !windows && !linux

package collectors

import (
	"context"

	"zenplus-agent/internal/model"
)

func hostPrerequisites(context.Context) []model.Prerequisite { return nil }

func hostTimeSource(context.Context) *model.TimeSource { return nil }
