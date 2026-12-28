package agent

import (
	"context"
	"testing"

	"zenplus-agent/internal/config"
	"zenplus-agent/internal/enroll"
	"zenplus-agent/internal/identity"
	"zenplus-agent/internal/runtime"
)

func TestPendingHostCollectionDoesNotOpenSpool(t *testing.T) {
	for _, state := range []enroll.Result{
		{},
		{AuthorizationState: "pending", Identity: identity.Identity{AgentID: "agent", ServerID: "old"}},
		{Enrolled: true, Identity: identity.Identity{AgentID: "agent"}},
		{Enrolled: true, Identity: identity.Identity{ServerID: "server"}},
	} {
		runCollection(context.Background(), config.Config{}, runtime.Paths{}, nil, nil, state, t.Logf)
	}
	ok := enroll.Result{Enrolled: true, Identity: identity.Identity{AgentID: "agent", ServerID: "server"}}
	if !canCollectHost(ok) {
		t.Fatal("authenticated collection must continue during a controller outage")
	}
}
