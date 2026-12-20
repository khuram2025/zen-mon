package agent

import (
	"encoding/json"
	"strings"
	"testing"

	"zenplus-agent/internal/model"
)

func TestPackageUploadRespectsLimit(t *testing.T) {
	rows := make([]map[string]any, 50)
	for i := range rows {
		rows[i] = map[string]any{"package_name": strings.Repeat("A", 100), "source": "rpm", "version": "1.2"}
	}
	batch := model.Batch{Inventory: map[string]any{"software": rows, "software_truncated": false, "os": "linux"}, Metrics: []model.Metric{{Kind: "agent_health"}}}
	b, err := marshalCollection(batch, 1200)
	if err != nil || len(b) > 1200 {
		t.Fatal("lost metrics batch", err)
	}
	var got model.Batch
	if err = json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	if got.Inventory["software_truncated"] != true || got.Inventory["os"] != "linux" || len(got.Metrics) != 1 || len(got.Inventory["software"].([]any)) == 0 {
		t.Fatal("invalid shortened inventory")
	}
	if batch.Inventory["software_truncated"] != false {
		t.Fatal("modified original")
	}
	delete(batch.Inventory, "software_truncated")
	legacy, _ := marshalCollection(batch, 1200)
	original, _ := json.Marshal(batch)
	if string(legacy) != string(original) {
		t.Fatal("changed legacy upload")
	}
}
