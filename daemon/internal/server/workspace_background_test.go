package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
	"testing/synctest"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestWorkspaceOwnershipReferenceFlight(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		owner := buildTestWorkspaceLease(t)
		g := owner.generation
		cache := newReferenceProbeCache()
		release := make(chan struct{})
		probe := func(ws workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
			if ws.ctx != g.ctx {
				t.Error("wrong producer generation")
			}
			<-release
			return referenceProbeSnapshot{}, nil
		}
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		for range 2 {
			go func() {
				if _, err := cache.getOrProbe(ctx, owner, "", false, probe); err == nil {
					t.Error("expected canceled waiter")
				}
			}()
			synctest.Wait()
		}
		assertWorkspaceRefs(t, g, 2)
		cancel()
		synctest.Wait()
		owner.Release()
		assertWorkspaceRefs(t, g, 1)
		cache.invalidate()
		close(release)
		synctest.Wait()
		assertWorkspaceRefs(t, g, 0)
		if _, err := cache.getOrProbe(t.Context(), owner, "", false, probe); err == nil || cache.flight != nil || cache.hasSnap {
			t.Fatal("failed retain published a flight or stale result")
		}
	})
}

func TestWorkspaceOwnershipSupersededScan(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		store := newLibraryScanStore()
		defer store.Close()
		owner := buildTestWorkspaceLease(t)
		release := make(chan struct{})
		var ran []string
		for _, name := range []string{"A", "B", "C"} {
			_, err := store.StartDeep(owner, name, func(_ context.Context, _ <-chan struct{}, _ func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
				ran = append(ran, name)
				<-release
				return &jobs.LibraryScanPlan{}, nil, false, nil
			})
			if err != nil {
				t.Error(err)
			}
			synctest.Wait()
		}
		owner.Release()
		assertWorkspaceRefs(t, owner.generation, 3)
		close(release)
		synctest.Wait()
		if len(ran) != 2 || ran[0] != "A" || ran[1] != "C" {
			t.Errorf("started scans %v, want A and C", ran)
		}
		assertWorkspaceRefs(t, owner.generation, 0)
	})
}

type blockedWorkspaceScan struct {
	*stubParityPreflight
	entered chan struct{}
}

func (b *blockedWorkspaceScan) LibraryScanQuick(ctx context.Context, _ jobs.LibraryScanRequest) (*jobs.LibraryScanQuickResult, error) {
	close(b.entered)
	<-ctx.Done()
	return nil, ctx.Err()
}

func TestWorkspaceOwnershipAcceptedScan(t *testing.T) {
	root := realServerTempDir(t)
	stub := &blockedWorkspaceScan{&stubParityPreflight{}, make(chan struct{})}
	s, ts, _, _, _ := startParityTestServer(t, stub, &recordingWorkerSpawner{}, []string{root}, root, nil, false, false)
	g := s.workspace
	status, body := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": root, "depth": "deep"}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if status != http.StatusAccepted {
		t.Fatalf("deep scan: %d %v", status, body)
	}
	select {
	case <-stub.entered:
	case <-time.After(5 * time.Second):
		t.Fatal("scan did not start")
	}
	assertWorkspaceRefs(t, g, 1)
	s.libraryScans.mu.Lock()
	done := s.libraryScans.deep.doneCh
	s.libraryScans.mu.Unlock()
	if _, err := s.UpdateWorkspace(nil, "", false); err != nil {
		t.Fatal(err)
	}
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("scan did not drain on invalidation")
	}
	assertWorkspaceRefs(t, g, 0)
}

func TestWorkspaceOwnershipScanLaunchError(t *testing.T) {
	store := newLibraryScanStore()
	defer store.Close()
	owner := buildTestWorkspaceLease(t)
	view, err := store.StartDeep(owner, "version", func(ctx context.Context, cancel <-chan struct{}, progress func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
		return runDeepScanSubprocess(ctx, "", jobs.LibraryScanRequest{}, cancel, progress)
	})
	if err != nil {
		t.Fatal(err)
	}
	owner.Release()
	store.activeWg.Wait()
	status, err := store.Status(1, view.ScanID)
	if err != nil || status.State != "failed" {
		t.Fatalf("scan status %v, error %v", status, err)
	}
	assertWorkspaceRefs(t, owner.generation, 0)
}

func TestWorkspaceOwnershipBorrowedProxy(t *testing.T) {
	s := &Server{workspace: buildTestWorkspaceGeneration(t), serverCtx: t.Context()}
	if owner, _, err := s.requireReferenceBackend(); err == nil || owner != nil {
		t.Fatal("missing backend returned a lease")
	}
	assertWorkspaceRefs(t, s.workspace, 0)
	owner := testWorkspaceLease(t, s.workspace)
	if _, err := s.UpdateWorkspace(&url.URL{Scheme: "http", Host: "127.0.0.1:9999"}, "new", false); err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	s.forwardToUpstream(w, httptest.NewRequest(http.MethodGet, "/", nil), upstreamForwardSpec{workspace: owner})
	if w.Code != http.StatusConflict {
		t.Fatalf("stale borrowed generation: %d", w.Code)
	}
	assertWorkspaceRefs(t, owner.generation, 1)
	assertWorkspaceRefs(t, s.workspace, 0)
	owner.Release()
	assertWorkspaceRefs(t, owner.generation, 0)
}
