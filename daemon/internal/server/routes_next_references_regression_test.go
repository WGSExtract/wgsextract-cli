package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestReferenceBackendConcurrentDestructiveSetting(t *testing.T) {
	s := &Server{preflight: &stubPreflightEvaluator{}}
	s.workspace = newWorkspaceGeneration(t.Context(), workspaceSnapshot{nativeJobs: &jobs.Manager{}})
	req := httptest.NewRequest(http.MethodPost, "/", nil)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; i < 1000; i++ {
			value := i%2 == 0
			s.restartStateMu.Lock()
			s.activeDestructiveAllowed = &value
			s.restartStateMu.Unlock()
		}
	}()
	for i := 0; i < 1000; i++ {
		if _, _, err := s.requireReferenceBackend(req); err != nil {
			t.Fatal(err)
		}
	}
	<-done
}

func TestUpstreamDownloadRejectsTruncatedBody(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", "100")
		io.WriteString(w, `{"id":"job"}`)
	}))
	defer upstream.Close()
	u, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	s := &Server{upstreamClient: upstream.Client()}
	_, herr := s.callUpstreamDownload(context.Background(), workspaceSnapshot{upstream: u}, map[string]any{}, "job", "")
	if herr == nil {
		t.Fatal("accepted truncated download response")
	}
}
