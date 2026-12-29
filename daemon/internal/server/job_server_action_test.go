package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
)

func TestServerOperationReleasesAdmissionBeforeFollowingEvents(t *testing.T) {
	gate := make(chan struct{}, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/ops/inspect":
			if len(gate) != 1 {
				t.Error("submission must own admission")
			}
			_, _ = w.Write([]byte(`{"id":"job"}`))
		case "/v1/jobs/job/events":
			select {
			case gate <- struct{}{}:
				<-gate
			default:
				t.Error("event follower still owns workspace admission")
			}
		case "/v1/jobs/job":
			_, _ = w.Write([]byte(`{"status":"succeeded"}`))
		}
	}))
	defer upstream.Close()
	address, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	ws := workspaceSnapshot{generation: 1, ctx: context.Background(), admissionGate: gate, upstream: address}
	s := &Server{workspace: newWorkspaceGeneration(t.Context(), ws), upstreamClient: upstream.Client()}
	_, handled, err := s.dispatchServerOperation(t.Context(), ws, "inspect", nil, false, nil, "", nil, func(map[string]any) {})
	if !handled || err != nil {
		t.Fatalf("dispatch: handled=%v err=%v", handled, err)
	}
	if len(gate) != 0 {
		t.Fatal("admission not released")
	}
}
