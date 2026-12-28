package server

import (
	"context"
	"net/http"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestNativeCapabilitiesBusyThenRetry(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	pref := &stubServerQueryPreflight{prepareFn: func(context.Context, jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
		close(entered)
		<-release
		return &jobs.PreparedSubmission{}, nil
	}}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir()}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	srv, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr, PreflightEvaluator: pref, MaxConcurrentPreflight: 1})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	releaseSlot := sync.OnceFunc(func() { close(release) })
	defer releaseSlot()
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}
	resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/system", nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("initial capabilities: %d %v", resp.StatusCode, body)
	}
	done := make(chan error, 1)
	go func() {
		_, err := srv.preflight.PrepareSubmission(context.Background(), jobs.PrepareRequest{})
		done <- err
	}()
	select {
	case <-entered:
	case <-time.After(3 * time.Second):
		t.Fatal("preflight did not enter")
	}
	resp, body = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/system", nil, headers)
	if resp.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("busy capabilities: %d %v", resp.StatusCode, body)
	}
	// Release explicitly; make the deferred release safe on assertion failures.
	releaseSlot()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("preflight did not finish")
	}
	resp, body = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/system", nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("retry capabilities: %d %v", resp.StatusCode, body)
	}
}
