package agent

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"zenplus-agent/internal/client"
	"zenplus-agent/internal/model"
	"zenplus-agent/internal/spool"
	"zenplus-agent/internal/uploader"
)

func TestAuxiliaryStoresDrainTheirOwnEventsAndStatus(t *testing.T) {
	for _, tc := range []struct{ name, field, kind string }{{"process_execution", "sources", "process_exec"}, {"file_integrity", "roots", "file_event"}} {
		t.Run(tc.name, func(t *testing.T) {
			received := make(chan model.Batch, 6)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var b model.Batch
				if err := json.NewDecoder(r.Body).Decode(&b); err != nil || b.Metrics == nil {
					http.Error(w, "metrics must be a list", 400)
					return
				}
				received <- b
				w.Header().Set("Content-Type", "application/json")
				json.NewEncoder(w).Encode(map[string]any{"ok": true, "accepted": len(b.Metrics), "rejected": 0})
			}))
			defer server.Close()
			api, err := client.New(server.URL, "", true, "agent", "test")
			if err != nil {
				t.Fatal(err)
			}
			main, aux := openUploadWorkerStore(t), openUploadWorkerStore(t)
			enqueue := func(s *spool.Store, id string, statusOnly bool) {
				b := model.Batch{AgentID: "agent", ServerID: "host", BatchID: id, Inventory: map[string]any{tc.name: map[string]any{tc.field: []any{}}}}
				if !statusOnly {
					b.Metrics = []model.Metric{{Kind: tc.kind, Timestamp: time.Now().UTC(), Data: map[string]any{}}}
				}
				body, err := json.Marshal(b)
				if err != nil {
					t.Fatal(err)
				}
				if _, err := s.Enqueue(id, body, 1024*1024); err != nil {
					t.Fatal(err)
				}
			}
			main.AdvanceReplayGeneration()
			enqueue(main, "main", false)
			worker := newUploadWorker(context.Background(), aux)
			defer worker.Close()
			for _, id := range []string{"event", "status"} {
				enqueue(aux, id, id == "status")
				worker.SetUploader(uploader.New(api, main, "agent", "host"))
				worker.SetEnabled(true)
				select {
				case got := <-received:
					if got.BatchID != id || got.Inventory[tc.name] == nil {
						t.Fatalf("sent %s, want %s", got.BatchID, id)
					}
				case <-time.After(3 * time.Second):
					t.Fatal("no upload")
				}
				deadline := time.After(3 * time.Second)
				for {
					select {
					case out := <-worker.Outcomes():
						if out.Err != nil || out.Quarantine.Depth != 0 {
							t.Fatalf("bad outcome: %+v", out)
						}
						if out.Uploaded == 0 {
							continue
						}
						if out.Queue.Depth != 0 || out.Uploaded != 1 {
							t.Fatalf("wrong queue outcome: %+v", out)
						}
					case <-deadline:
						t.Fatal("no acknowledgement")
					}
					break
				}
				worker.SetEnabled(false)
				if st, err := main.Stats(); err != nil || st.Depth != 1 {
					t.Fatalf("main queue altered: %+v %v", st, err)
				}
			}
		})
	}
}
