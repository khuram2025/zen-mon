//go:build windows

package collectors

import (
	"context"
	"testing"

	"zenplus-agent/internal/config"
)

// The update and task lists come only from a policy that turns them on.
func TestInventoryPatchListsFollowPolicy(t *testing.T) {
	off := Result{Inventory: map[string]any{}, Errors: map[string]string{}}
	collectInventory(context.Background(), &off, config.PatchInventoryConfig{})
	if _, ok := off.Inventory["updates"]; ok {
		t.Fatal("updates collected without the policy")
	}
	if _, ok := off.Inventory["scheduled_tasks"]; ok {
		t.Fatal("scheduled tasks collected without the policy")
	}
	on := Result{Inventory: map[string]any{}, Errors: map[string]string{}}
	collectInventory(context.Background(), &on, config.PatchInventoryConfig{Updates: true, ScheduledTasks: true})
	u, ok := on.Inventory["updates"].(map[string]any)
	if !ok {
		t.Fatalf("updates missing: %v", on.Errors["update_inventory"])
	}
	if _, ok := u["pending_restart"]; !ok {
		t.Fatal("restart state missing")
	}
	tk, ok := on.Inventory["scheduled_tasks"].(map[string]any)
	if !ok || len(tk["items"].([]map[string]any)) == 0 {
		t.Fatalf("scheduled tasks missing: %v", on.Errors["task_inventory"])
	}
}
