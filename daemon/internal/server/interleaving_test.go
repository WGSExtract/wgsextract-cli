package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func writeMinimalBundleManifest(t *testing.T, dir, id string) {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", dir, err)
	}
	raw := map[string]any{
		"id":          id,
		"displayName": "Test Bundle " + id,
		"pages":       []any{},
	}
	data, err := json.Marshal(raw)
	if err != nil {
		t.Fatalf("marshal manifest: %v", err)
	}
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), data, 0o644); err != nil {
		t.Fatalf("write manifest: %v", err)
	}
}

// TestInterleavingStateSaveVsBundleSelectNoWaitGroupRace deterministically forces a Classic
// state.json save to reach saveBundleStatePatch after handleBundleLoad has set
// setupContextChanging = true and completed admittedStateWritesWg.Wait().
// Regression for #2294: saveBundleStatePatch must check setupContextChanging and call
// admittedStateWritesWg.Add(1) atomically under bundleMu.RLock() so no late state write
// can race admittedStateWritesWg.Wait() or commit after bundle transition drain completed.
func TestInterleavingStateSaveVsBundleSelectNoWaitGroupRace(t *testing.T) {
	tmp := t.TempDir()
	bundle1 := filepath.Join(tmp, "bundle1")
	bundle2 := filepath.Join(tmp, "bundle2")
	writeMinimalBundleManifest(t, bundle1, "bundle-one")
	writeMinimalBundleManifest(t, bundle2, "bundle-two")

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundle1,
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	admitEntered := make(chan struct{})
	releaseLateWrite := make(chan struct{})
	lateWriteDone := make(chan error, 1)
	var admitOnce sync.Once
	var waitOnce sync.Once

	testHookBeforeStateWriteAdmit = func() {
		admitOnce.Do(func() {
			close(admitEntered)
			<-releaseLateWrite
		})
	}
	testHookAfterStateWriteWait = func() {
		waitOnce.Do(func() {
			// admittedStateWritesWg.Wait() has already returned while setupContextChanging == true.
			// Release the late saveBundleStatePatch and wait for it to finish before handleBundleLoad
			// clears setupContextChanging.
			close(releaseLateWrite)
			err := <-lateWriteDone
			lateWriteDone <- err
		})
	}
	t.Cleanup(func() {
		testHookBeforeStateWriteAdmit = nil
		testHookAfterStateWriteWait = nil
	})

	// Late state write (e.g. verify==nil caller like workspace move or pre-switch save) pauses
	// right before admitting itself to admittedStateWritesWg.
	go func() {
		_, err := srv.saveBundleStatePatch(bundle1, map[string]any{"selectedPageID": "stale-page"}, nil)
		lateWriteDone <- err
	}()
	<-admitEntered

	// /api/bundle/load sets setupContextChanging = true and drains admittedStateWritesWg.Wait().
	srv.RememberPickedBundle(bundle2)
	selectBody, _ := json.Marshal(map[string]any{"path": bundle2})
	selectReq := httptest.NewRequest(http.MethodPost, "/api/bundle/load", bytes.NewReader(selectBody))
	selectReq.Host = "127.0.0.1:48201"
	selectReq.RemoteAddr = "127.0.0.1:54322"
	selectReq.Header.Set("Content-Type", "application/json")
	selectReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	selectReq = auth.WithLocalPort(selectReq, 48201)
	selectRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(selectRec, selectReq)
	waitOnce.Do(func() { close(releaseLateWrite) })

	lateErr := <-lateWriteDone
	if selectRec.Code != http.StatusOK {
		t.Fatalf("expected bundle load 200, got %d: %s", selectRec.Code, selectRec.Body.String())
	}
	var httpErr *auth.HTTPError
	if !errors.As(lateErr, &httpErr) || httpErr.Status != http.StatusPreconditionFailed {
		t.Fatalf("expected late state save during bundle transition to fail with 412, got %v", lateErr)
	}
	if _, err := os.Stat(filepath.Join(bundle1, "state.json")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("late state save must not have written bundle1/state.json after drain, stat err=%v", err)
	}
}

// TestInterleavingConcurrentClassicStateSavesPreserveAllPatchesAndMonotonicConsent verifies
// that concurrent Classic state.json saves serialize cleanly under the file lock without
// losing disjoint fields, finishedJob history entries, or monotonic health consent version.
func TestInterleavingConcurrentClassicStateSavesPreserveAllPatchesAndMonotonicConsent(t *testing.T) {
	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "bundle")
	writeMinimalBundleManifest(t, bundleDir, "classic-bundle")

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundleDir,
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	start := make(chan struct{})
	patches := []map[string]any{
		{
			"selectedPageID":            "tools",
			"healthTasksConsentVersion": 2,
			"finishedJob":               map[string]any{"id": "job-a", "status": "succeeded"},
		},
		{
			"colorTheme":                "dark",
			"healthTasksAcknowledged":   false,
			"healthTasksConsentVersion": 0,
			"finishedJob":               map[string]any{"id": "job-b", "status": "succeeded"},
		},
		{
			"uiMode":      "advanced",
			"finishedJob": map[string]any{"id": "job-c", "status": "failed"},
		},
	}

	errs := make([]error, len(patches))
	var wg sync.WaitGroup
	for i, patch := range patches {
		wg.Add(1)
		go func(idx int, p map[string]any) {
			defer wg.Done()
			<-start
			_, errs[idx] = srv.saveBundleStatePatch(bundleDir, p, nil)
		}(i, patch)
	}
	close(start)
	wg.Wait()

	for i, perr := range errs {
		if perr != nil {
			t.Fatalf("patch %d failed: %v", i, perr)
		}
	}

	finalState := srv.readBundleState(bundleDir)
	if finalState["selectedPageID"] != "tools" {
		t.Fatalf("lost selectedPageID: %#v", finalState["selectedPageID"])
	}
	if finalState["colorTheme"] != "dark" {
		t.Fatalf("lost colorTheme: %#v", finalState["colorTheme"])
	}
	if finalState["uiMode"] != "advanced" {
		t.Fatalf("lost uiMode: %#v", finalState["uiMode"])
	}
	if parseHealthGateConsentVersion(finalState["healthTasksConsentVersion"]) != 2 {
		t.Fatalf("expected monotonic healthTasksConsentVersion=2, got %#v", finalState["healthTasksConsentVersion"])
	}
	if ack, _ := finalState["healthTasksAcknowledged"].(bool); !ack {
		t.Fatalf("expected healthTasksAcknowledged=true, got %#v", finalState["healthTasksAcknowledged"])
	}

	hist, _ := finalState["jobHistory"].([]any)
	seen := make(map[string]bool)
	for _, item := range hist {
		if m, ok := item.(map[string]any); ok {
			if id, ok := m["id"].(string); ok {
				seen[id] = true
			}
		}
	}
	for _, want := range []string{"job-a", "job-b", "job-c"} {
		if !seen[want] {
			t.Fatalf("lost finishedJob %q in concurrent state saves; got %#v", want, hist)
		}
	}
}

// TestInterleavingReferenceProbeCacheSupersededFlightNeverOverwritesFreshSnapshot forces
// an older non-forced probe flight (fl1) to complete AFTER a newer force=true flight (fl2)
// has already committed a fresh snapshot.
// Regression for #2294: fl1 must NOT overwrite fl2's fresh snapshot in referenceProbeCache.
func TestInterleavingReferenceProbeCacheSupersededFlightNeverOverwritesFreshSnapshot(t *testing.T) {
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("keep_awake = false\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	cache := newReferenceProbeCache()
	ws := workspaceSnapshot{generation: 1, ctx: context.Background()}

	fl1Entered := make(chan struct{})
	releaseFl1 := make(chan struct{})
	fl1Done := make(chan referenceProbeSnapshot, 1)

	go func() {
		snap, herr := cache.getOrProbe(context.Background(), ws, cfgPath, false, func(context.Context) (referenceProbeSnapshot, *auth.HTTPError) {
			close(fl1Entered)
			<-releaseFl1
			return referenceProbeSnapshot{
				StatusJSON: json.RawMessage(`{"version":"stale-v1"}`),
				Paths:      referenceWatchedPaths{ConfigPath: cfgPath},
			}, nil
		})
		if herr != nil {
			t.Errorf("fl1 failed: %v", herr)
		}
		fl1Done <- snap
	}()

	<-fl1Entered

	// While fl1 is still blocked, a force=true probe runs and completes FIRST with fresh-v2.
	freshSnap, herr := cache.getOrProbe(context.Background(), ws, cfgPath, true, func(context.Context) (referenceProbeSnapshot, *auth.HTTPError) {
		return referenceProbeSnapshot{
			StatusJSON: json.RawMessage(`{"version":"fresh-v2"}`),
			Paths:      referenceWatchedPaths{ConfigPath: cfgPath},
		}, nil
	})
	if herr != nil {
		t.Fatalf("fl2 failed: %v", herr)
	}
	if string(freshSnap.StatusJSON) != `{"version":"fresh-v2"}` {
		t.Fatalf("unexpected fl2 snapshot: %s", freshSnap.StatusJSON)
	}

	// Now let the superseded fl1 finish AFTER fl2.
	close(releaseFl1)
	<-fl1Done

	// Subsequent warm read must serve fresh-v2 from cache without re-probing.
	var reProbed atomic.Int32
	warmSnap, herr := cache.getOrProbe(context.Background(), ws, cfgPath, false, func(context.Context) (referenceProbeSnapshot, *auth.HTTPError) {
		reProbed.Add(1)
		return referenceProbeSnapshot{}, nil
	})
	if herr != nil {
		t.Fatalf("warm read failed: %v", herr)
	}
	if reProbed.Load() != 0 {
		t.Fatalf("expected warm cache hit, got %d extra probes", reProbed.Load())
	}
	if string(warmSnap.StatusJSON) != `{"version":"fresh-v2"}` {
		t.Fatalf("superseded flight overwrote fresh reference cache: got %s, want fresh-v2", warmSnap.StatusJSON)
	}
}

// TestInterleavingToolsProbeCacheSupersededFlightNeverOverwritesFreshSnapshot forces
// an older toolsProbeCache flight to complete AFTER a newer force=true flight committed
// a fresh snapshot.
// Regression for #2294: the stale flight must NOT overwrite the newer cached payload.
func TestInterleavingToolsProbeCacheSupersededFlightNeverOverwritesFreshSnapshot(t *testing.T) {
	cache := newToolsProbeCache()
	ws := workspaceSnapshot{generation: 1, ctx: context.Background()}
	keyFn := func(epoch uint64) toolsCacheKey {
		return toolsCacheKey{WorkspaceGen: ws.generation, Epoch: epoch, Diagnostics: false}
	}

	fl1Entered := make(chan struct{})
	releaseFl1 := make(chan struct{})
	fl1Done := make(chan struct{})

	go func() {
		defer close(fl1Done)
		_, err := cache.getOrProbe(context.Background(), ws, false, false, keyFn, func(context.Context) (json.RawMessage, bool, error) {
			close(fl1Entered)
			<-releaseFl1
			return json.RawMessage(`{"tools":"stale-v1"}`), true, nil
		})
		if err != nil {
			t.Errorf("fl1 failed: %v", err)
		}
	}()

	<-fl1Entered

	raw2, err := cache.getOrProbe(context.Background(), ws, false, true, keyFn, func(context.Context) (json.RawMessage, bool, error) {
		return json.RawMessage(`{"tools":"fresh-v2"}`), true, nil
	})
	if err != nil {
		t.Fatalf("fl2 failed: %v", err)
	}
	if string(raw2) != `{"tools":"fresh-v2"}` {
		t.Fatalf("unexpected fl2 payload: %s", raw2)
	}

	close(releaseFl1)
	<-fl1Done

	var reProbed atomic.Int32
	warmRaw, err := cache.getOrProbe(context.Background(), ws, false, false, keyFn, func(context.Context) (json.RawMessage, bool, error) {
		reProbed.Add(1)
		return nil, false, nil
	})
	if err != nil {
		t.Fatalf("warm read failed: %v", err)
	}
	if reProbed.Load() != 0 {
		t.Fatalf("expected warm cache hit, got %d extra probes", reProbed.Load())
	}
	if string(warmRaw) != `{"tools":"fresh-v2"}` {
		t.Fatalf("superseded flight overwrote fresh tools cache: got %s, want fresh-v2", warmRaw)
	}
}

// deadlineBlockingResponseWriter blocks Write until SetWriteDeadline expires the write,
// allowing deterministic zero-sleep verification of SSE stream_writer Interrupt/Close.
type deadlineBlockingResponseWriter struct {
	header        http.Header
	writeEntered  chan struct{}
	unblockCh     chan struct{}
	enterOnce     sync.Once
	unblockOnce   sync.Once
	mu            sync.Mutex
	deadlinePast  bool
	statusWritten bool
	body          bytes.Buffer
}

func newDeadlineBlockingResponseWriter() *deadlineBlockingResponseWriter {
	return &deadlineBlockingResponseWriter{
		header:       make(http.Header),
		writeEntered: make(chan struct{}),
		unblockCh:    make(chan struct{}),
	}
}

func (w *deadlineBlockingResponseWriter) Header() http.Header { return w.header }
func (w *deadlineBlockingResponseWriter) WriteHeader(int) {
	w.mu.Lock()
	w.statusWritten = true
	w.mu.Unlock()
}
func (w *deadlineBlockingResponseWriter) Flush() {}
func (w *deadlineBlockingResponseWriter) SetWriteDeadline(t time.Time) error {
	if !t.IsZero() && !t.After(time.Now().Add(50*time.Millisecond)) {
		w.mu.Lock()
		w.deadlinePast = true
		w.mu.Unlock()
		w.unblockOnce.Do(func() { close(w.unblockCh) })
	}
	return nil
}
func (w *deadlineBlockingResponseWriter) Write(p []byte) (int, error) {
	w.enterOnce.Do(func() { close(w.writeEntered) })
	<-w.unblockCh
	w.mu.Lock()
	past := w.deadlinePast
	w.mu.Unlock()
	if past {
		return 0, os.ErrDeadlineExceeded
	}
	return w.body.Write(p)
}

// TestInterleavingEventStreamWriterInterruptUnblocksStalledWriteWithoutDeadlock proves that
// Interrupt() / context cancellation unblocks an in-flight SSE Write without acquiring sw.mu,
// marks the stream broken, and lets Close() complete immediately.
func TestInterleavingEventStreamWriterInterruptUnblocksStalledWriteWithoutDeadlock(t *testing.T) {
	bw := newDeadlineBlockingResponseWriter()
	req := httptest.NewRequest(http.MethodGet, "/api/run?stream=sse", nil)
	sw := newEventStreamWriterWithTimeout(bw, req, 5*time.Second)

	ctx, cancel := context.WithCancel(context.Background())
	unbind := sw.BindCancel(ctx)
	defer unbind()

	emitErrCh := make(chan error, 1)
	go func() {
		emitErrCh <- sw.Emit(map[string]any{"type": "progress", "percent": 10})
	}()

	// Wait until Emit is holding sw.mu and blocked inside bw.Write.
	<-bw.writeEntered

	// Cancel context -> BindCancel invokes sw.Interrupt() -> expires write deadline without deadlocking on sw.mu.
	cancel()

	err := <-emitErrCh
	if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("expected deadline error from interrupted write, got %v", err)
	}
	if err := sw.Emit(map[string]any{"type": "progress", "percent": 20}); !errors.Is(err, ErrStreamBroken) {
		t.Fatalf("expected ErrStreamBroken after broken write, got %v", err)
	}
	sw.Close()
}

// TestInterleavingLibraryScanStoreSupersedeAndCloseStrictSerialization verifies that
// starting a second deep scan cancels the first and waits strictly for runner #1 to exit
// before invoking runner #2 (zero concurrent deep runners), and Close() drains cleanly
// while rejecting subsequent StartDeep calls with 503 stopping.
func TestInterleavingLibraryScanStoreSupersedeAndCloseStrictSerialization(t *testing.T) {
	st := newLibraryScanStore()

	var activeRunners atomic.Int32
	var maxActive atomic.Int32
	scan1Entered := make(chan struct{})
	scan1SawCancel := make(chan struct{})
	releaseScan1Exit := make(chan struct{})
	scan2Entered := make(chan struct{})
	releaseScan2 := make(chan struct{})

	enter := func() {
		cur := activeRunners.Add(1)
		for {
			prev := maxActive.Load()
			if cur <= prev || maxActive.CompareAndSwap(prev, cur) {
				break
			}
		}
	}

	view1, herr := st.StartDeep(1, "v1", func(cancelCh <-chan struct{}, _ func(map[string]any)) (map[string]any, map[string]any, bool, map[string]string) {
		enter()
		defer activeRunners.Add(-1)
		close(scan1Entered)
		<-cancelCh
		close(scan1SawCancel)
		<-releaseScan1Exit
		return nil, nil, true, nil
	})
	if herr != nil {
		t.Fatalf("StartDeep #1 failed: %v", herr)
	}
	scan1ID, _ := view1["scan_id"].(string)
	<-scan1Entered

	// StartDeep #2 cancels #1 and must NOT invoke runner #2 until runner #1 exits.
	view2, herr := st.StartDeep(1, "v2", func(cancelCh <-chan struct{}, _ func(map[string]any)) (map[string]any, map[string]any, bool, map[string]string) {
		enter()
		defer activeRunners.Add(-1)
		close(scan2Entered)
		select {
		case <-releaseScan2:
			return map[string]any{"entries": []any{}}, map[string]any{"files": 1}, false, nil
		case <-cancelCh:
			return nil, nil, true, nil
		}
	})
	if herr != nil {
		t.Fatalf("StartDeep #2 failed: %v", herr)
	}
	scan2ID, _ := view2["scan_id"].(string)

	// Runner #1 must observe cancellation while runner #2 is still blocked on <-prevDone.
	<-scan1SawCancel
	select {
	case <-scan2Entered:
		t.Fatal("runner #2 started before superseded runner #1 exited")
	default:
	}

	// Let runner #1 exit -> runner #2 starts now.
	close(releaseScan1Exit)
	<-scan2Entered

	if maxActive.Load() != 1 {
		t.Fatalf("expected strict serialization (maxActive=1), got %d", maxActive.Load())
	}
	if _, err := st.Status(1, scan1ID); err == nil || err.Status != http.StatusNotFound {
		t.Fatalf("expected superseded scan1 to be 404, got %v", err)
	}

	// Close cancels scan #2 and waits for activeWg.
	closeDone := make(chan struct{})
	go func() {
		defer close(closeDone)
		st.Close()
	}()
	<-closeDone

	if _, err := st.StartDeep(1, "v3", func(<-chan struct{}, func(map[string]any)) (map[string]any, map[string]any, bool, map[string]string) {
		return nil, nil, false, nil
	}); err == nil || err.Status != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 stopping after Close, got %v", err)
	}
	if status, err := st.Status(1, scan2ID); err != nil || status["state"] != "cancelled" {
		t.Fatalf("expected scan2 cancelled after Close, got status=%v err=%v", status, err)
	}
}
