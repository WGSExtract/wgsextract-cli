package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobserver"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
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

func desktopJSONRequest(ctx context.Context, method, target string, body []byte, extraHeaders map[string]string) *http.Request {
	req := httptest.NewRequest(method, target, bytes.NewReader(body)).WithContext(ctx)
	req.Host = "127.0.0.1:48201"
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	for k, v := range extraHeaders {
		req.Header.Set(k, v)
	}
	return auth.WithLocalPort(req, 48201)
}

// TestInterleavingStateSaveVsBundleSelectNoWaitGroupRace deterministically forces a Classic
// state.json save to reach saveBundleStatePatch after handleBundleLoad has set
// setupContextChanging = true and completed draining admitted state writes.
// Regression for #2294: saveBundleStatePatch must check setupContextChanging and increment
// admittedStateWrites atomically under bundleMu so no late state write can race drain or
// commit after bundle transition drain completed. A separate HTTP save holds its body
// across that switch and a successful replacement-bundle save; it must not reuse a
// predecode bundle snapshot or alter either bundle's persisted state.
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

	initialSave := httptest.NewRecorder()
	srv.Handler().ServeHTTP(initialSave, desktopJSONRequest(context.Background(), http.MethodPost, "/api/state/save",
		[]byte(`{"bundleGeneration":0,"state":{"selectedPageID":"original-page"}}`), nil))
	if initialSave.Code != http.StatusOK {
		t.Fatalf("initial state save: %d: %s", initialSave.Code, initialSave.Body.String())
	}
	readState := func(root string) []byte {
		t.Helper()
		data, err := os.ReadFile(filepath.Join(root, "state.json"))
		if err != nil {
			t.Fatal(err)
		}
		return data
	}
	initialState := readState(bundle1)

	admitEntered := make(chan struct{})
	releaseLateWrite := make(chan struct{})
	lateWriteDone := make(chan error, 1)
	var admitOnce sync.Once
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseLateWrite) }) }
	t.Cleanup(release)

	srv.onBeforeStateWriteAdmit = func() {
		admitOnce.Do(func() {
			close(admitEntered)
			<-releaseLateWrite
		})
	}
	srv.onAfterStateWriteWait = func() {
		// State write drain has completed while setupContextChanging == true.
		// Release the late saveBundleStatePatch and wait for it to finish before handleBundleLoad
		// clears setupContextChanging.
		release()
		err := <-lateWriteDone
		lateWriteDone <- err
	}

	// Late state write pauses right before admitting itself under bundleMu.
	go func() {
		_, err := srv.saveBundleStatePatch(bundle1, map[string]any{"selectedPageID": "stale-page"}, nil)
		lateWriteDone <- err
	}()
	select {
	case <-admitEntered:
	case lerr := <-lateWriteDone:
		t.Fatalf("late state write exited before admit barrier: %v", lerr)
	}

	var replacementState []byte
	req := desktopJSONRequest(context.Background(), http.MethodPost, "/api/state/save", nil, nil)
	req.Body = io.NopCloser(&generationChangingReader{
		Reader: strings.NewReader(`{"bundleGeneration":0,"state":{"selectedPageID":"delayed-page"}}`),
		change: func() {
			// Decode cannot finish until the real bundle switch and B's save finish.
			srv.RememberPickedBundle(bundle2)
			selectBody, _ := json.Marshal(map[string]any{"path": bundle2})
			selectRec := httptest.NewRecorder()
			srv.Handler().ServeHTTP(selectRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/bundle/load", selectBody, nil))
			release()

			lateErr := <-lateWriteDone
			if selectRec.Code != http.StatusOK {
				t.Fatalf("expected bundle load 200, got %d: %s", selectRec.Code, selectRec.Body.String())
			}
			var httpErr *auth.HTTPError
			if !errors.As(lateErr, &httpErr) || httpErr.Status != http.StatusPreconditionFailed {
				t.Fatalf("expected late state save during bundle transition to fail with 412, got %v", lateErr)
			}
			if !bytes.Equal(readState(bundle1), initialState) {
				t.Fatal("late state save changed bundle1/state.json after drain")
			}

			replacementSave := httptest.NewRecorder()
			srv.Handler().ServeHTTP(replacementSave, desktopJSONRequest(context.Background(), http.MethodPost, "/api/state/save",
				[]byte(`{"bundleGeneration":1,"state":{"selectedPageID":"replacement-page"}}`), nil))
			if replacementSave.Code != http.StatusOK {
				t.Fatalf("replacement state save: %d: %s", replacementSave.Code, replacementSave.Body.String())
			}
			replacementState = readState(bundle2)
			var saved map[string]any
			if err := json.Unmarshal(replacementState, &saved); err != nil {
				t.Fatal(err)
			}
			if saved["selectedPageID"] != "replacement-page" {
				t.Fatalf("replacement bundle did not persist its page: %s", replacementState)
			}
		},
	})
	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, req)
	var response struct {
		Code string `json:"code"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil {
		t.Fatal(err)
	}
	if rec.Code != http.StatusPreconditionFailed || response.Code != "stale_bundle_generation" {
		t.Errorf("delayed state save: %d: %s; want 412 stale_bundle_generation", rec.Code, rec.Body.String())
	}
	if !bytes.Equal(readState(bundle1), initialState) {
		t.Error("delayed state save changed bundle1/state.json")
	}
	if !bytes.Equal(readState(bundle2), replacementState) {
		t.Error("delayed state save changed bundle2/state.json")
	}
}

// TestInterleavingCancelledBundleLoadDrainAllowsSubsequentStateWrites deterministically
// cancels handleBundleLoad while an admitted state.json write (W0) is still in flight,
// then admits a new state write (W1) and retries the load while both writes are still pending.
// Regression for #2294: cancellation must leave admission usable, and successful replacement
// must wait for both old-bundle writes to publish before committing the new generation.
func TestInterleavingCancelledBundleLoadDrainAllowsSubsequentStateWrites(t *testing.T) {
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

	w0InLock := make(chan struct{})
	releaseW0 := make(chan struct{})
	var releaseW0Once sync.Once
	unblockW0 := func() { releaseW0Once.Do(func() { close(releaseW0) }) }
	t.Cleanup(unblockW0)

	w0Done := make(chan error, 1)
	go func() {
		_, err := srv.saveBundleStatePatch(bundle1, map[string]any{"colorTheme": "dark"}, func() error {
			close(w0InLock)
			<-releaseW0
			return nil
		})
		w0Done <- err
	}()
	select {
	case <-w0InLock:
	case werr := <-w0Done:
		t.Fatalf("W0 exited before entering lock: %v", werr)
	}

	// Start handleBundleLoad with a cancellable context; cancel it right as it begins waiting
	// on admittedStateWritesIdle while W0 still holds admittedStateWrites == 1.
	loadCtx, cancelLoad := context.WithCancel(context.Background())
	defer cancelLoad()

	waitReached := make(chan struct{})
	var waitOnce sync.Once
	srv.onBeforeStateWriteWait = func() {
		waitOnce.Do(func() {
			close(waitReached)
			cancelLoad()
		})
	}

	srv.RememberPickedBundle(bundle2)
	loadBody, _ := json.Marshal(map[string]any{"path": bundle2})
	loadRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(loadRec, desktopJSONRequest(loadCtx, http.MethodPost, "/api/bundle/load", loadBody, nil))
	select {
	case <-waitReached:
	default:
		t.Fatalf("expected handleBundleLoad to reach onBeforeStateWriteWait before returning (code=%d body=%s)", loadRec.Code, loadRec.Body.String())
	}

	if loadRec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected cancelled bundle load to return 503, got %d: %s", loadRec.Code, loadRec.Body.String())
	}

	// Clear the hook and immediately issue a NEW state write (W1) while W0 is STILL in flight,
	// waiting deterministically for admittedStateWrites to reach 2 before releasing W0.
	srv.bundleMu.Lock()
	srv.onBeforeStateWriteWait = nil
	srv.bundleMu.Unlock()

	w1Done := make(chan error, 1)
	go func() {
		_, err := srv.saveBundleStatePatch(bundle1, map[string]any{"selectedPageID": "after-cancel"}, nil)
		w1Done <- err
	}()

	w1Deadline := time.Now().Add(5 * time.Second)
	for {
		srv.bundleMu.RLock()
		count := srv.admittedStateWrites
		srv.bundleMu.RUnlock()
		if count == 2 {
			break
		}
		if time.Now().After(w1Deadline) {
			unblockW0()
			t.Fatalf("timed out waiting for W1 to reach admittedStateWrites==2 (count=%d)", count)
		}
		select {
		case err := <-w1Done:
			unblockW0()
			t.Fatalf("W1 exited before reaching admittedStateWrites==2: %v", err)
		default:
			runtime.Gosched()
		}
	}

	// Retry successfully while BOTH old-bundle writes are still admitted. The commit
	// must not overtake their disk publication, even after the earlier cancelled drain.
	retryReached := make(chan struct{})
	srv.onBeforeStateWriteWait = func() {
		srv.bundleMu.RLock()
		root, generation := srv.bundleRoot, srv.bundleGeneration
		srv.bundleMu.RUnlock()
		if root != bundle1 || generation != 0 {
			t.Errorf("bundle committed before admitted state writes published: root=%q generation=%d", root, generation)
		}
		close(retryReached)
	}
	srv.onAfterStateWriteWait = func() {
		st := srv.readBundleState(bundle1)
		if st["colorTheme"] != "dark" || st["selectedPageID"] != "after-cancel" {
			t.Errorf("successful bundle load drained before both writes published: %#v", st)
		}
	}
	srv.RememberPickedBundle(bundle2)
	retryRec := httptest.NewRecorder()
	retryDone := make(chan struct{})
	go func() {
		defer close(retryDone)
		srv.Handler().ServeHTTP(retryRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/bundle/load", loadBody, nil))
	}()
	defer func() {
		unblockW0()
		<-retryDone
	}()
	select {
	case <-retryReached:
	case <-retryDone:
		t.Fatalf("retry exited before draining admitted state writes: %d %s", retryRec.Code, retryRec.Body.String())
	}

	unblockW0()
	if err := <-w0Done; err != nil {
		t.Fatalf("W0 failed: %v", err)
	}
	if err := <-w1Done; err != nil {
		t.Fatalf("W1 failed after cancelled bundle load: %v", err)
	}

	st := srv.readBundleState(bundle1)
	if st["colorTheme"] != "dark" || st["selectedPageID"] != "after-cancel" {
		t.Fatalf("expected both W0 and W1 persisted cleanly, got %#v", st)
	}

	<-retryDone
	if retryRec.Code != http.StatusOK {
		t.Fatalf("expected retry bundle load 200, got %d: %s", retryRec.Code, retryRec.Body.String())
	}
	srv.bundleMu.RLock()
	root, generation := srv.bundleRoot, srv.bundleGeneration
	srv.bundleMu.RUnlock()
	if root != bundle2 || generation != 1 {
		t.Fatalf("expected replacement bundle after publication, got root=%q generation=%d", root, generation)
	}
}

// TestInterleavingCancelledBundleLoadWithZeroWritersDoesNotCommit proves that when
// handleBundleLoad's context is cancelled with 0 admitted state writes (idle drain),
// stopCtx.Err() is still checked before committing so the bundle and generation stay unchanged.
func TestInterleavingCancelledBundleLoadWithZeroWritersDoesNotCommit(t *testing.T) {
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

	loadCtx, cancelLoad := context.WithCancel(context.Background())
	defer cancelLoad()

	waitReached := make(chan struct{})
	var waitOnce sync.Once
	srv.onBeforeStateWriteWait = func() {
		waitOnce.Do(func() {
			close(waitReached)
			cancelLoad()
		})
	}

	srv.RememberPickedBundle(bundle2)
	loadBody, _ := json.Marshal(map[string]any{"path": bundle2})
	loadRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(loadRec, desktopJSONRequest(loadCtx, http.MethodPost, "/api/bundle/load", loadBody, nil))
	select {
	case <-waitReached:
	default:
		t.Fatalf("expected handleBundleLoad to reach onBeforeStateWriteWait (code=%d body=%s)", loadRec.Code, loadRec.Body.String())
	}

	if loadRec.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected cancelled idle bundle load to return 503, got %d: %s", loadRec.Code, loadRec.Body.String())
	}

	srv.bundleMu.RLock()
	gotRoot := srv.bundleRoot
	gotGen := srv.bundleGeneration
	gotChanging := srv.setupContextChanging
	srv.bundleMu.RUnlock()
	if gotRoot != bundle1 || gotGen != 0 || gotChanging {
		t.Fatalf("cancelled idle bundle load mutated bundle state: root=%q gen=%d changing=%v", gotRoot, gotGen, gotChanging)
	}
}

// TestInterleavingWorkspaceMoveSerializedWithBundleLoad proves that workspace relocation
// and bundle loading serialize strictly on bundleTransitionMu: a bundle load cannot overlap
// an active workspace move or cause its post-move state.json rewrite to fail with 412, and
// a workspace move carrying a stale generation header after a bundle switch is rejected
// with 412 before touching any files on disk.
func TestInterleavingWorkspaceMoveSerializedWithBundleLoad(t *testing.T) {
	tmp := t.TempDir()
	bundle1 := filepath.Join(tmp, "bundle1")
	bundle2 := filepath.Join(tmp, "bundle2")
	oldWS := filepath.Join(tmp, "ws-old")
	newWS := filepath.Join(tmp, "ws-new")
	writeMinimalBundleManifest(t, bundle1, "bundle-one")
	writeMinimalBundleManifest(t, bundle2, "bundle-two")
	if err := os.MkdirAll(oldWS, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(oldWS, "marker.txt"), []byte("workspace-data"), 0o600); err != nil {
		t.Fatal(err)
	}
	initState := map[string]any{
		"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
	}
	initStateRaw, _ := json.Marshal(initState)
	if err := os.WriteFile(filepath.Join(bundle1, "state.json"), initStateRaw, 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundle1,
		WorkspaceDir:        oldWS,
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	// 1. Run real default workspace move concurrently with a bundle load; bundleTransitionMu
	// must serialize them so the move rewrites bundle1/state.json cleanly BEFORE bundle2 loads.
	moveEnteredStateRewrite := make(chan struct{})
	releaseStateRewrite := make(chan struct{})
	var admitOnce sync.Once
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseStateRewrite) }) }
	t.Cleanup(release)

	srv.onBeforeStateWriteAdmit = func() {
		admitOnce.Do(func() {
			close(moveEnteredStateRewrite)
			<-releaseStateRewrite
		})
	}

	moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
	moveRec := httptest.NewRecorder()
	moveDone := make(chan struct{})
	go func() {
		defer close(moveDone)
		req := desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		})
		srv.Handler().ServeHTTP(moveRec, req)
	}()

	select {
	case <-moveEnteredStateRewrite:
	case <-moveDone:
		t.Fatalf("workspace move finished before state.json rewrite: code=%d body=%s", moveRec.Code, moveRec.Body.String())
	}

	// Prove handleWorkspaceMove actually owns bundleTransitionMu before launching handleBundleLoad.
	if srv.bundleTransitionMu.TryLock() {
		srv.bundleTransitionMu.Unlock()
		t.Fatal("expected handleWorkspaceMove to hold bundleTransitionMu while paused before state.json rewrite")
	}

	// Launch /api/bundle/load while workspace move is paused right before its state.json rewrite.
	srv.RememberPickedBundle(bundle2)
	loadBody, _ := json.Marshal(map[string]any{"path": bundle2})
	loadRec := httptest.NewRecorder()
	loadDone := make(chan struct{})
	go func() {
		defer close(loadDone)
		srv.Handler().ServeHTTP(loadRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/bundle/load", loadBody, nil))
	}()

	// Wait deterministically until handleBundleLoad has consumed the picked bundle and
	// reached bundleTransitionMu.Lock(), proving genuine contention with handleWorkspaceMove.
	for {
		srv.pickedBundlesMu.Lock()
		_, stillPicked := srv.pickedBundles[bundle2]
		srv.pickedBundlesMu.Unlock()
		if !stillPicked {
			break
		}
		select {
		case <-loadDone:
			t.Fatalf("bundle load exited early before blocking on bundleTransitionMu: code=%d body=%s", loadRec.Code, loadRec.Body.String())
		default:
			runtime.Gosched()
		}
	}

	// Because handleWorkspaceMove holds bundleTransitionMu, bundle load must NOT have flipped
	// setupContextChanging or switched the bundle yet.
	srv.bundleMu.RLock()
	changing := srv.setupContextChanging
	curRoot := srv.bundleRoot
	srv.bundleMu.RUnlock()
	if changing || curRoot != bundle1 {
		t.Fatalf("bundle load overlapped workspace move: setupContextChanging=%v bundleRoot=%q", changing, curRoot)
	}

	release()
	<-moveDone
	<-loadDone

	if moveRec.Code != http.StatusOK || !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"complete"`)) {
		t.Fatalf("workspace move failed: code=%d body=%s", moveRec.Code, moveRec.Body.String())
	}
	if loadRec.Code != http.StatusOK {
		t.Fatalf("queued bundle load failed: code=%d body=%s", loadRec.Code, loadRec.Body.String())
	}

	// Verify bundle1/state.json was rewritten to point to newWS (not discarded!).
	st := srv.readBundleState(bundle1)
	cfgPaths, _ := st["configFilePaths"].(map[string]any)
	wantCfg := filepath.Join(newWS, "config.toml")
	if cfgPaths["main"] != wantCfg {
		t.Fatalf("workspace move failed to persist relocated state.json: got %#v, want %q", cfgPaths["main"], wantCfg)
	}

	// 2. A stale-generation workspace move arriving after bundle load must fail with 412
	// BEFORE touching any files on disk.
	staleDest := filepath.Join(tmp, "ws-stale-dest")
	staleBody, _ := json.Marshal(map[string]any{"folder": staleDest})
	staleRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(staleRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", staleBody, map[string]string{
		"X-WGSE-Bundle-Generation": "0",
	}))
	if staleRec.Code != http.StatusPreconditionFailed {
		t.Fatalf("expected 412 for stale-generation workspace move, got %d: %s", staleRec.Code, staleRec.Body.String())
	}
	if _, err := os.Stat(staleDest); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("stale workspace move must not touch target dir, stat err=%v", err)
	}
}

// TestInterleavingWorkspaceMoveRollsBackOnStateRewriteFailure injects a state.json rewrite
// failure AFTER the workspace directory has moved to newWS, proving defaultMoveWorkspace
// rolls the directory and config.toml cleanly back to oldWS so the active workspace still
// contains the original files.
func TestInterleavingWorkspaceMoveRollsBackOnStateRewriteFailure(t *testing.T) {
	tmp := t.TempDir()
	bundle1 := filepath.Join(tmp, "bundle1")
	oldWS := filepath.Join(tmp, "ws-old")
	newWS := filepath.Join(tmp, "ws-new")
	writeMinimalBundleManifest(t, bundle1, "bundle-one")
	if err := os.MkdirAll(oldWS, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(oldWS, "marker.txt"), []byte("original-workspace-data"), 0o600); err != nil {
		t.Fatal(err)
	}
	origCfg := fmt.Sprintf("outdir = %q\nexternal_dest = %q\n",
		filepath.ToSlash(filepath.Join(oldWS, "out")),
		filepath.ToSlash(filepath.Join(newWS, "preexisting")),
	)
	if err := os.WriteFile(filepath.Join(oldWS, "config.toml"), []byte(origCfg), 0o600); err != nil {
		t.Fatal(err)
	}
	initStateRaw, _ := json.Marshal(map[string]any{
		"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
	})
	statePath := filepath.Join(bundle1, "state.json")
	if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundle1,
		WorkspaceDir:        oldWS,
		ConfigFilePath:      filepath.Join(oldWS, "config.toml"),
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	// Replace state.json with a directory right after the workspace moved to newWS and right
	// before saveBundleStatePatch runs so saveBundleStatePatch fails with ErrNotRegular on all OSes.
	var breakOnce sync.Once
	srv.onBeforeStateWriteAdmit = func() {
		breakOnce.Do(func() {
			_ = os.Remove(statePath)
			_ = os.Mkdir(statePath, 0o700)
		})
	}

	moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
	moveRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
		"X-WGSE-Bundle-Generation": "0",
	}))

	if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
		t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
	}

	activeWS := srv.activeWorkspaceDir()
	if activeWS != oldWS {
		t.Fatalf("expected active workspace to remain %q after rollback, got %q", oldWS, activeWS)
	}
	gotMarker, err := os.ReadFile(filepath.Join(activeWS, "marker.txt"))
	if err != nil || string(gotMarker) != "original-workspace-data" {
		t.Fatalf("active workspace missing original marker.txt after rollback: data=%q err=%v", gotMarker, err)
	}
	gotCfgRaw, err := os.ReadFile(filepath.Join(activeWS, "config.toml"))
	if err != nil || string(gotCfgRaw) != origCfg {
		t.Fatalf("expected rolled-back config.toml restored verbatim, got %q want %q (err=%v)", gotCfgRaw, origCfg, err)
	}
	if _, err := os.Stat(newWS); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected rolled-back destination %q to be gone, stat err=%v", newWS, err)
	}
}

// TestInterleavingWorkspaceMoveSymlinkRootRollbackRestoresActualConfigTarget verifies that
// when the workspace root itself is a relative symlink (A/ws -> data) moved to B/ws,
// rollback restores B/data/config.toml directly in place instead of remapping it onto
// A/data/config.toml, leaving A/data/config.toml completely untouched.
func TestInterleavingWorkspaceMoveSymlinkRootRollbackRestoresActualConfigTarget(t *testing.T) {
	tmp := t.TempDir()
	bundle1 := filepath.Join(tmp, "bundle1")
	dirA := filepath.Join(tmp, "A")
	dirB := filepath.Join(tmp, "B")
	dataA := filepath.Join(dirA, "data")
	dataB := filepath.Join(dirB, "data")
	oldWS := filepath.Join(dirA, "ws")
	newWS := filepath.Join(dirB, "ws")

	writeMinimalBundleManifest(t, bundle1, "bundle-one")
	for _, d := range []string{dataA, dataB} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("data", oldWS); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlink unavailable on Windows: %v", err)
		}
		t.Fatalf("symlink A/ws -> data: %v", err)
	}

	cfgAPath := filepath.Join(dataA, "config.toml")
	cfgBPath := filepath.Join(dataB, "config.toml")
	origACfg := fmt.Sprintf("label = \"A-original\"\noutdir = %q\n", filepath.ToSlash(filepath.Join(oldWS, "a-out")))
	origBCfg := fmt.Sprintf("label = \"B-original\"\noutdir = %q\n", filepath.ToSlash(filepath.Join(oldWS, "b-out")))
	if err := os.WriteFile(cfgAPath, []byte(origACfg), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgBPath, []byte(origBCfg), 0o600); err != nil {
		t.Fatal(err)
	}

	initStateRaw, _ := json.Marshal(map[string]any{
		"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
	})
	statePath := filepath.Join(bundle1, "state.json")
	if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:            testDesktopToken,
		BundleRoot:          bundle1,
		WorkspaceDir:        oldWS,
		ConfigFilePath:      filepath.Join(oldWS, "config.toml"),
		AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	// Fail state.json rewrite right after A/ws was renamed to B/ws and B/data/config.toml was rewritten.
	var breakOnce sync.Once
	srv.onBeforeStateWriteAdmit = func() {
		breakOnce.Do(func() {
			_ = os.Remove(statePath)
			_ = os.Mkdir(statePath, 0o700)
		})
	}

	moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
	moveRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
		"X-WGSE-Bundle-Generation": "0",
	}))

	if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
		t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
	}
	if got := srv.activeWorkspaceDir(); got != oldWS {
		t.Fatalf("expected active workspace to remain %q, got %q", oldWS, got)
	}
	if linkTarget, err := os.Readlink(oldWS); err != nil || linkTarget != "data" {
		t.Fatalf("expected A/ws symlink restored to 'data', got %q (err=%v)", linkTarget, err)
	}
	if _, err := os.Lstat(newWS); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected B/ws to be gone after rollback, lstat err=%v", err)
	}
	gotB, err := os.ReadFile(cfgBPath)
	if err != nil || string(gotB) != origBCfg {
		t.Fatalf("expected B/data/config.toml restored verbatim, got %q want %q (err=%v)", gotB, origBCfg, err)
	}
	gotA, err := os.ReadFile(cfgAPath)
	if err != nil || string(gotA) != origACfg {
		t.Fatalf("expected A/data/config.toml untouched, got %q want %q (err=%v)", gotA, origACfg, err)
	}
}

// TestInterleavingWorkspaceMoveRollbackPreservesConcurrentConfigEdit deterministically
// interleaves a successful config.toml save AFTER defaultMoveWorkspace releases the config
// lock and BEFORE rollback reacquires it (both through a symlinked external config.toml and
// a regular in-workspace config.toml). Rollback must preserve all concurrent edits while
// reverting only path references rewritten by the failed move that still hold our values.
func TestInterleavingWorkspaceMoveRollbackPreservesConcurrentConfigEdit(t *testing.T) {
	t.Run("symlink_external_config", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		oldWS := filepath.Join(tmp, "ws-old")
		newWS := filepath.Join(tmp, "ws-new")
		extDir := filepath.Join(tmp, "external")
		extraAllowed := filepath.Join(tmp, "extra-allowed")
		customOverride := filepath.Join(tmp, "custom-override")

		writeMinimalBundleManifest(t, bundle1, "bundle-one")
		for _, d := range []string{oldWS, extDir, extraAllowed} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(oldWS, "marker.txt"), []byte("ws-marker"), 0o600); err != nil {
			t.Fatal(err)
		}

		extCfg := filepath.Join(extDir, "config.toml")
		origOutDir := filepath.Join(oldWS, "out")
		origCustomDir := filepath.Join(oldWS, "custom")
		preExistingDest := filepath.Join(newWS, "preexisting")
		origAllowedWS := filepath.Join(oldWS, "data")
		preAllowedDest := filepath.Join(newWS, "pre-allowed")
		if err := writeConfigTOMLDocAtomically(extCfg, map[string]any{
			"keep_awake":           false,
			"threads":              int64(4),
			"outdir":               origOutDir,
			"custom_dir":           origCustomDir,
			"external_dest":        preExistingDest,
			"server_allowed_paths": []any{origAllowedWS, preAllowedDest},
		}); err != nil {
			t.Fatalf("write external config.toml: %v", err)
		}
		if err := os.Symlink(extCfg, filepath.Join(oldWS, "config.toml")); err != nil {
			if runtime.GOOS == "windows" {
				t.Skipf("symlink unavailable on Windows: %v", err)
			}
			t.Fatalf("symlink config.toml -> external: %v", err)
		}

		initStateRaw, _ := json.Marshal(map[string]any{
			"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
		})
		statePath := filepath.Join(bundle1, "state.json")
		if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
			t.Fatal(err)
		}

		srv, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        oldWS,
			ConfigFilePath:      extCfg,
			AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
		})
		if err != nil {
			t.Fatalf("New server: %v", err)
		}
		defer srv.Close()

		resolvedExtCfg, err := auth.RealPathAllowingMissing(extCfg)
		if err != nil {
			t.Fatalf("resolve extCfg: %v", err)
		}

		var hookErr error
		var once sync.Once
		srv.onBeforeStateWriteAdmit = func() {
			once.Do(func() {
				// 1. Interleave a real desktop HTTP settings save while the move holds no config lock.
				saveBody, _ := json.Marshal(map[string]any{
					"path":   extCfg,
					"target": resolvedExtCfg,
					"values": map[string]any{"keep_awake": true},
				})
				saveRec := httptest.NewRecorder()
				srv.Handler().ServeHTTP(saveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/next/settings/save", saveBody, nil))
				if saveRec.Code != http.StatusOK {
					hookErr = fmt.Errorf("concurrent /api/next/settings/save failed: status=%d body=%s", saveRec.Code, saveRec.Body.String())
					return
				}

				// 2. Also interleave additional external edits under WithSettingsFileLock:
				//    an unrelated key, an explicit override of a relocated path key, and
				//    an appended server_allowed_paths entry.
				hookErr = auth.WithSettingsFileLock(extCfg, func(lockedTarget string) error {
					doc, rerr := readConfigTOMLDoc(lockedTarget)
					if rerr != nil {
						return rerr
					}
					doc["theme"] = "dark"
					doc["threads"] = int64(8)
					doc["custom_dir"] = customOverride
					curRoots := extractAllowedRoots(doc)
					doc["server_allowed_paths"] = append(curRoots, extraAllowed)
					return writeConfigTOMLDocAtomically(lockedTarget, doc)
				})

				// 3. Force state.json rewrite to fail so defaultMoveWorkspace triggers rollback.
				_ = os.Remove(statePath)
				_ = os.Mkdir(statePath, 0o700)
			})
		}

		moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
		moveRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		}))

		if hookErr != nil {
			t.Fatalf("interleaving hook failed: %v", hookErr)
		}
		if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
			t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
		}
		if got := srv.activeWorkspaceDir(); got != oldWS {
			t.Fatalf("expected active workspace to remain %q after rollback, got %q", oldWS, got)
		}
		if _, err := os.Stat(newWS); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected rolled-back destination %q to be gone, stat err=%v", newWS, err)
		}

		gotDoc, err := readConfigTOMLDoc(extCfg)
		if err != nil {
			t.Fatalf("read external config.toml after rollback: %v", err)
		}
		if got, _ := gotDoc["keep_awake"].(bool); !got {
			t.Fatalf("rollback clobbered concurrent HTTP keep_awake=true save: got %#v", gotDoc["keep_awake"])
		}
		if got, _ := gotDoc["theme"].(string); got != "dark" {
			t.Fatalf("rollback clobbered concurrent theme=dark edit: got %#v", gotDoc["theme"])
		}
		if got, _ := gotDoc["threads"].(int64); got != 8 {
			t.Fatalf("rollback clobbered concurrent threads=8 edit: got %#v", gotDoc["threads"])
		}
		if got, _ := gotDoc["outdir"].(string); got != origOutDir {
			t.Fatalf("expected untouched relocated outdir reverted to %q, got %q", origOutDir, got)
		}
		if got, _ := gotDoc["custom_dir"].(string); got != customOverride {
			t.Fatalf("rollback clobbered concurrent custom_dir override %q, got %q", customOverride, got)
		}
		if got, _ := gotDoc["external_dest"].(string); got != preExistingDest {
			t.Fatalf("rollback corrupted pre-existing external_dest %q, got %q", preExistingDest, got)
		}
		gotRoots := extractAllowedRoots(gotDoc)
		wantRoots := []string{origAllowedWS, preAllowedDest, extraAllowed}
		if len(gotRoots) != len(wantRoots) {
			t.Fatalf("unexpected server_allowed_paths after rollback: got %#v, want %#v", gotRoots, wantRoots)
		}
		for i := range wantRoots {
			if gotRoots[i] != wantRoots[i] {
				t.Fatalf("server_allowed_paths[%d] = %q, want %q (all=%#v)", i, gotRoots[i], wantRoots[i], gotRoots)
			}
		}
	})

	t.Run("regular_workspace_config", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		oldWS := filepath.Join(tmp, "ws-old")
		newWS := filepath.Join(tmp, "ws-new")

		writeMinimalBundleManifest(t, bundle1, "bundle-one")
		if err := os.MkdirAll(oldWS, 0o755); err != nil {
			t.Fatal(err)
		}
		origOutDir := filepath.Join(oldWS, "out")
		preExistingDest := filepath.Join(newWS, "preexisting")
		cfgPath := filepath.Join(oldWS, "config.toml")
		if err := writeConfigTOMLDocAtomically(cfgPath, map[string]any{
			"keep_awake":    false,
			"outdir":        origOutDir,
			"external_dest": preExistingDest,
		}); err != nil {
			t.Fatalf("write config.toml: %v", err)
		}

		initStateRaw, _ := json.Marshal(map[string]any{
			"configFilePaths": map[string]any{"main": cfgPath},
		})
		statePath := filepath.Join(bundle1, "state.json")
		if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
			t.Fatal(err)
		}

		srv, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        oldWS,
			ConfigFilePath:      cfgPath,
			AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
		})
		if err != nil {
			t.Fatalf("New server: %v", err)
		}
		defer srv.Close()

		var hookErr error
		var once sync.Once
		srv.onBeforeStateWriteAdmit = func() {
			once.Do(func() {
				movedCfg := filepath.Join(newWS, "config.toml")
				hookErr = auth.WithSettingsFileLock(movedCfg, func(lockedTarget string) error {
					doc, rerr := readConfigTOMLDoc(lockedTarget)
					if rerr != nil {
						return rerr
					}
					doc["keep_awake"] = true
					doc["use_type"] = "WES"
					return writeConfigTOMLDocAtomically(lockedTarget, doc)
				})
				_ = os.Remove(statePath)
				_ = os.Mkdir(statePath, 0o700)
			})
		}

		moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
		moveRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		}))

		if hookErr != nil {
			t.Fatalf("interleaving hook failed: %v", hookErr)
		}
		if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
			t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
		}
		if got := srv.activeWorkspaceDir(); got != oldWS {
			t.Fatalf("expected active workspace to remain %q after rollback, got %q", oldWS, got)
		}

		gotDoc, err := readConfigTOMLDoc(cfgPath)
		if err != nil {
			t.Fatalf("read restored config.toml: %v", err)
		}
		if got, _ := gotDoc["keep_awake"].(bool); !got {
			t.Fatalf("rollback clobbered concurrent keep_awake=true edit: got %#v", gotDoc["keep_awake"])
		}
		if got, _ := gotDoc["use_type"].(string); got != "WES" {
			t.Fatalf("rollback clobbered concurrent use_type=WES edit: got %#v", gotDoc["use_type"])
		}
		if got, _ := gotDoc["outdir"].(string); got != origOutDir {
			t.Fatalf("expected relocated outdir reverted to %q, got %q", origOutDir, got)
		}
		if got, _ := gotDoc["external_dest"].(string); got != preExistingDest {
			t.Fatalf("rollback corrupted pre-existing external_dest %q, got %q", preExistingDest, got)
		}
	})

	t.Run("array_prefix_and_nested_tables", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		oldWS := filepath.Join(tmp, "ws-old")
		newWS := filepath.Join(tmp, "ws-new")
		extraPath := filepath.Join(tmp, "extra-root")

		writeMinimalBundleManifest(t, bundle1, "bundle-one")
		if err := os.MkdirAll(oldWS, 0o755); err != nil {
			t.Fatal(err)
		}

		// Case 1: [new/x, old/x] -> rewritten [new/x, new/x] + concurrent append extra.
		// Positional prefix matching must preserve slot 0 (new/x) and restore slot 1 (old/x).
		newX := filepath.Join(newWS, "shared")
		oldX := filepath.Join(oldWS, "shared")

		// Case 2: array of tables with a relocated table + pre-existing table + appended table.
		oldT1 := filepath.Join(oldWS, "table-one")
		newT2 := filepath.Join(newWS, "table-two")
		newT3 := filepath.Join(newWS, "table-three")

		// Case 3: ambiguous removal from [new/dup, old/dup] -> [new/dup, new/dup] -> [new/dup].
		newDup := filepath.Join(newWS, "dup")
		oldDup := filepath.Join(oldWS, "dup")

		// Case 4: same-length swap [old/a, old/b] -> [new/a, new/b] -> concurrent swap [new/b, new/a].
		// Must revert to [old/b, old/a], preserving the user's swapped order.
		oldA := filepath.Join(oldWS, "swap-a")
		oldB := filepath.Join(oldWS, "swap-b")

		cfgPath := filepath.Join(oldWS, "config.toml")
		if err := writeConfigTOMLDocAtomically(cfgPath, map[string]any{
			"ordered_paths":   []any{newX, oldX},
			"ambiguous_paths": []any{newDup, oldDup},
			"swapped_paths":   []any{oldA, oldB},
			"entries": []any{
				map[string]any{"name": "moved", "dir": oldT1},
				map[string]any{"name": "preexisting", "dir": newT2},
			},
		}); err != nil {
			t.Fatalf("write config.toml: %v", err)
		}

		initStateRaw, _ := json.Marshal(map[string]any{
			"configFilePaths": map[string]any{"main": cfgPath},
		})
		statePath := filepath.Join(bundle1, "state.json")
		if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
			t.Fatal(err)
		}

		srv, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        oldWS,
			ConfigFilePath:      cfgPath,
			AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
		})
		if err != nil {
			t.Fatalf("New server: %v", err)
		}
		defer srv.Close()

		var hookErr error
		var once sync.Once
		srv.onBeforeStateWriteAdmit = func() {
			once.Do(func() {
				movedCfg := filepath.Join(newWS, "config.toml")
				hookErr = auth.WithSettingsFileLock(movedCfg, func(lockedTarget string) error {
					doc, rerr := readConfigTOMLDoc(lockedTarget)
					if rerr != nil {
						return rerr
					}
					if ordered, ok := doc["ordered_paths"].([]any); ok {
						doc["ordered_paths"] = append(ordered, extraPath)
					}
					if entries, ok := doc["entries"].([]any); ok {
						doc["entries"] = append(entries, map[string]any{
							"name": "added",
							"dir":  newT3,
						})
					}
					doc["ambiguous_paths"] = []any{newDup}
					if swapped, ok := doc["swapped_paths"].([]any); ok && len(swapped) == 2 {
						doc["swapped_paths"] = []any{swapped[1], swapped[0]}
					}
					return writeConfigTOMLDocAtomically(lockedTarget, doc)
				})
				_ = os.Remove(statePath)
				_ = os.Mkdir(statePath, 0o700)
			})
		}

		moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
		moveRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		}))

		if hookErr != nil {
			t.Fatalf("interleaving hook failed: %v", hookErr)
		}
		if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
			t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
		}
		if got := srv.activeWorkspaceDir(); got != oldWS {
			t.Fatalf("expected active workspace to remain %q after rollback, got %q", oldWS, got)
		}

		gotDoc, err := readConfigTOMLDoc(cfgPath)
		if err != nil {
			t.Fatalf("read restored config.toml: %v", err)
		}

		// Verify Case 1: [new/x, old/x, extra] (NOT [old/x, new/x, extra]!).
		gotOrdered, _ := gotDoc["ordered_paths"].([]any)
		wantOrdered := []string{newX, oldX, extraPath}
		if len(gotOrdered) != len(wantOrdered) {
			t.Fatalf("ordered_paths len = %d (%#v), want %#v", len(gotOrdered), gotOrdered, wantOrdered)
		}
		for i, want := range wantOrdered {
			if got, _ := gotOrdered[i].(string); got != want {
				t.Fatalf("ordered_paths[%d] = %q, want %q (all=%#v)", i, got, want, gotOrdered)
			}
		}

		// Verify Case 2: array of tables reverted original moved table while keeping pre-existing & appended tables.
		gotEntries, _ := gotDoc["entries"].([]any)
		wantEntries := []struct {
			name string
			dir  string
		}{
			{name: "moved", dir: oldT1},
			{name: "preexisting", dir: newT2},
			{name: "added", dir: newT3},
		}
		if len(gotEntries) != len(wantEntries) {
			t.Fatalf("entries len = %d (%#v), want %d", len(gotEntries), gotEntries, len(wantEntries))
		}
		for i, want := range wantEntries {
			tbl, _ := gotEntries[i].(map[string]any)
			if tbl["name"] != want.name || tbl["dir"] != want.dir {
				t.Fatalf("entries[%d] = %#v, want name=%q dir=%q", i, tbl, want.name, want.dir)
			}
		}

		// Verify Case 3: ambiguous removal left conservatively untouched as [new/dup].
		gotAmbig, _ := gotDoc["ambiguous_paths"].([]any)
		if len(gotAmbig) != 1 || gotAmbig[0] != newDup {
			t.Fatalf("ambiguous_paths = %#v, want conservative [%q]", gotAmbig, newDup)
		}

		// Verify Case 4: same-length swap [old/a, old/b] -> [new/b, new/a] reverted to [old/b, old/a].
		gotSwapped, _ := gotDoc["swapped_paths"].([]any)
		wantSwapped := []string{oldB, oldA}
		if len(gotSwapped) != len(wantSwapped) {
			t.Fatalf("swapped_paths len = %d (%#v), want %#v", len(gotSwapped), gotSwapped, wantSwapped)
		}
		for i, want := range wantSwapped {
			if got, _ := gotSwapped[i].(string); got != want {
				t.Fatalf("swapped_paths[%d] = %q, want %q (all=%#v)", i, got, want, gotSwapped)
			}
		}
	})
}

// TestInterleavingWorkspaceMoveFailedRollbackPersistsDestinationAcrossRestart deterministically
// triggers a state.json rewrite failure whose rollback cannot restore oldWS (because oldWS is
// occupied by a non-empty directory). It proves that the recovery branch persists usersWorkspaces
// to dest so a restarted desktop/server instance opens at dest, and that any persistence failure
// is surfaced alongside dest and the triggering state-write error.
func TestInterleavingWorkspaceMoveFailedRollbackPersistsDestinationAcrossRestart(t *testing.T) {
	writeBundleManifestWithDefaultWS := func(t *testing.T, dir, id string) {
		t.Helper()
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", dir, err)
		}
		raw := map[string]any{
			"id":                    id,
			"displayName":           "Test Bundle " + id,
			"defaultUsersWorkspace": "~/wgs-test-restart",
			"pages":                 []any{},
		}
		data, err := json.Marshal(raw)
		if err != nil {
			t.Fatalf("marshal manifest: %v", err)
		}
		if err := os.WriteFile(filepath.Join(dir, "manifest.json"), data, 0o644); err != nil {
			t.Fatalf("write manifest: %v", err)
		}
	}

	t.Run("persists_usersWorkspaces_for_restart", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		appData := filepath.Join(tmp, "appdata")
		settingsPath := filepath.Join(appData, "settings.json")
		oldWS := filepath.Join(tmp, "ws-old")
		newWS := filepath.Join(tmp, "ws-new")

		writeBundleManifestWithDefaultWS(t, bundle1, "bundle-one")
		for _, d := range []string{appData, oldWS} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(oldWS, "marker.txt"), []byte("moved-workspace-data"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := writeConfigTOMLDocAtomically(filepath.Join(oldWS, "config.toml"), map[string]any{
			"outdir": filepath.Join(oldWS, "out"),
		}); err != nil {
			t.Fatal(err)
		}
		initStateRaw, _ := json.Marshal(map[string]any{
			"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
		})
		statePath := filepath.Join(bundle1, "state.json")
		if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
			t.Fatal(err)
		}

		srv1, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        oldWS,
			ConfigFilePath:      filepath.Join(oldWS, "config.toml"),
			AppSettingsFilePath: settingsPath,
		})
		if err != nil {
			t.Fatalf("New srv1: %v", err)
		}

		var once sync.Once
		srv1.onBeforeStateWriteAdmit = func() {
			once.Do(func() {
				// 1. Fail state.json rewrite deterministically across all OSes.
				_ = os.Remove(statePath)
				_ = os.Mkdir(statePath, 0o700)
				// 2. Occupy oldWS with a non-empty directory so os.Rename(newWS, oldWS) fails
				//    in rollbackMove on Linux, macOS, and Windows.
				_ = os.MkdirAll(oldWS, 0o755)
				_ = os.WriteFile(filepath.Join(oldWS, "blocker.txt"), []byte("blocks-rollback"), 0o600)
			})
		}

		moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
		moveRec := httptest.NewRecorder()
		srv1.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		}))

		if !bytes.Contains(moveRec.Body.Bytes(), []byte(`"type":"error"`)) {
			t.Fatalf("expected stream error event on state.json rewrite failure, got code=%d body=%s", moveRec.Code, moveRec.Body.String())
		}
		if got := srv1.activeWorkspaceDir(); got != newWS {
			t.Fatalf("expected live server to adopt destination %q when rollback failed, got %q", newWS, got)
		}
		if got := srv1.activeConfigFilePath(); got != filepath.Join(newWS, "config.toml") {
			t.Fatalf("expected live server config path relocated to %q, got %q", filepath.Join(newWS, "config.toml"), got)
		}
		srv1.Close()

		// Verify settings.json persisted usersWorkspaces["bundle-one"] = newWS.
		settingsDoc, unreadable, ioErr := readAppSettingsFile(settingsPath)
		if ioErr != nil || unreadable || settingsDoc == nil {
			t.Fatalf("expected readable settings.json after failed rollback: doc=%#v unreadable=%v err=%v", settingsDoc, unreadable, ioErr)
		}
		wsMap, _ := settingsDoc["usersWorkspaces"].(map[string]any)
		if got, _ := wsMap["bundle-one"].(string); got != newWS {
			t.Fatalf("expected persisted usersWorkspaces[bundle-one]=%q, got %#v (all=%#v)", newWS, wsMap["bundle-one"], settingsDoc)
		}

		// Simulate desktop restart: resolve the bundle's users workspace from settings.json
		// (matching Tauri backend.rs / runner.ResolveUsersWorkspaceForUninstall) and start a
		// fresh daemon instance with that resolved workspace.
		manifest, err := runner.LoadManifestFromRoot(bundle1)
		if err != nil {
			t.Fatalf("LoadManifestFromRoot: %v", err)
		}
		resolvedWS, err := runner.ResolveUsersWorkspaceForUninstall(manifest, appData)
		if err != nil {
			t.Fatalf("ResolveUsersWorkspaceForUninstall: %v", err)
		}
		if resolvedWS != newWS {
			t.Fatalf("restart resolved workspace %q, want moved destination %q", resolvedWS, newWS)
		}

		// Clear the injected state.json directory before booting the restarted server so
		// GET /api/manifest verifies end-to-end bootstrap on the persisted destination.
		_ = os.Remove(statePath)

		srv2, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        resolvedWS,
			ConfigFilePath:      filepath.Join(resolvedWS, "config.toml"),
			AppSettingsFilePath: settingsPath,
		})
		if err != nil {
			t.Fatalf("New srv2: %v", err)
		}
		defer srv2.Close()

		manifestRec := httptest.NewRecorder()
		srv2.Handler().ServeHTTP(manifestRec, desktopJSONRequest(context.Background(), http.MethodGet, "/api/manifest", nil, nil))
		if manifestRec.Code != http.StatusOK {
			t.Fatalf("restarted /api/manifest failed: status=%d body=%s", manifestRec.Code, manifestRec.Body.String())
		}
		var manifestPayload map[string]any
		if err := json.Unmarshal(manifestRec.Body.Bytes(), &manifestPayload); err != nil {
			t.Fatalf("decode /api/manifest: %v", err)
		}
		if got, _ := manifestPayload["usersWorkspacePath"].(string); got != newWS {
			t.Fatalf("restarted daemon reported usersWorkspacePath=%q, want %q", got, newWS)
		}
		gotMarker, err := os.ReadFile(filepath.Join(resolvedWS, "marker.txt"))
		if err != nil || string(gotMarker) != "moved-workspace-data" {
			t.Fatalf("restarted workspace missing moved marker.txt: data=%q err=%v", gotMarker, err)
		}
	})

	t.Run("reports_persistence_failure_with_destination", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		appData := filepath.Join(tmp, "appdata")
		settingsPath := filepath.Join(appData, "settings.json")
		oldWS := filepath.Join(tmp, "ws-old")
		newWS := filepath.Join(tmp, "ws-new")

		writeBundleManifestWithDefaultWS(t, bundle1, "bundle-one")
		for _, d := range []string{appData, oldWS} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(oldWS, "marker.txt"), []byte("moved-workspace-data"), 0o600); err != nil {
			t.Fatal(err)
		}
		initStateRaw, _ := json.Marshal(map[string]any{
			"configFilePaths": map[string]any{"main": filepath.Join(oldWS, "config.toml")},
		})
		statePath := filepath.Join(bundle1, "state.json")
		if err := os.WriteFile(statePath, initStateRaw, 0o600); err != nil {
			t.Fatal(err)
		}

		srv, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			WorkspaceDir:        oldWS,
			ConfigFilePath:      filepath.Join(oldWS, "config.toml"),
			AppSettingsFilePath: settingsPath,
		})
		if err != nil {
			t.Fatalf("New srv: %v", err)
		}
		defer srv.Close()

		var once sync.Once
		srv.onBeforeStateWriteAdmit = func() {
			once.Do(func() {
				// 1. Fail state.json rewrite.
				_ = os.Remove(statePath)
				_ = os.Mkdir(statePath, 0o700)
				// 2. Block rollback rename of newWS -> oldWS.
				_ = os.MkdirAll(oldWS, 0o755)
				_ = os.WriteFile(filepath.Join(oldWS, "blocker.txt"), []byte("blocks-rollback"), 0o600)
				// 3. Make settings.json unreadable/unwritable (a directory) so persistUsersWorkspace fails.
				_ = os.Remove(settingsPath)
				_ = os.Mkdir(settingsPath, 0o700)
			})
		}

		moveBody, _ := json.Marshal(map[string]any{"folder": newWS})
		moveRec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(moveRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/workspace-location/move", moveBody, map[string]string{
			"X-WGSE-Bundle-Generation": "0",
		}))

		if got := srv.activeWorkspaceDir(); got != newWS {
			t.Fatalf("expected live server to still adopt destination %q, got %q", newWS, got)
		}

		// Parse the terminal NDJSON error event and verify it includes the triggering
		// state-write error, the actual destination path, and the persistence failure.
		var errEvent map[string]any
		for _, line := range strings.Split(strings.TrimSpace(moveRec.Body.String()), "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			var ev map[string]any
			if jerr := json.Unmarshal([]byte(line), &ev); jerr == nil && ev["type"] == "error" {
				errEvent = ev
			}
		}
		if errEvent == nil {
			t.Fatalf("expected terminal error event, got body=%s", moveRec.Body.String())
		}
		errMsg, _ := errEvent["error"].(string)
		if !strings.Contains(errMsg, newWS) {
			t.Fatalf("expected error message to report destination %q, got %q", newWS, errMsg)
		}
		if !strings.Contains(errMsg, "persist usersWorkspaces") || !strings.Contains(errMsg, "Could not read app settings file") {
			t.Fatalf("expected error message to report usersWorkspaces persistence failure, got %q", errMsg)
		}
		if !strings.Contains(errMsg, "state") && !strings.Contains(errMsg, "regular") && !strings.Contains(errMsg, "directory") {
			t.Fatalf("expected error message to preserve triggering state-write error, got %q", errMsg)
		}
	})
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
	cache.observedPaths = &referenceWatchedPaths{ConfigPath: cfgPath}
	owner := buildTestWorkspaceLease(t)

	fl1Entered := make(chan struct{})
	releaseFl1 := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseFl1) }) }
	t.Cleanup(release)

	type fl1Result struct {
		snap referenceProbeSnapshot
		herr *auth.HTTPError
	}
	fl1Done := make(chan fl1Result, 1)

	go func() {
		snap, herr := cache.getOrProbe(context.Background(), owner, cfgPath, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
			close(fl1Entered)
			<-releaseFl1
			return referenceProbeSnapshot{
				StatusJSON: json.RawMessage(`{"version":"stale-v1"}`),
				Paths:      referenceWatchedPaths{ConfigPath: cfgPath},
			}, nil
		})
		fl1Done <- fl1Result{snap: snap, herr: herr}
	}()

	select {
	case <-fl1Entered:
	case res := <-fl1Done:
		t.Fatalf("fl1 exited before probe barrier: %+v", res)
	}

	// While fl1 is still blocked, a force=true probe runs and completes FIRST with fresh-v2.
	freshSnap, herr := cache.getOrProbe(context.Background(), owner, cfgPath, true, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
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
	release()
	if res := <-fl1Done; res.herr != nil {
		t.Fatalf("fl1 failed: %v", res.herr)
	}

	// Subsequent warm read must serve fresh-v2 from cache without re-probing.
	var reProbed atomic.Int32
	warmSnap, herr := cache.getOrProbe(context.Background(), owner, cfgPath, false, func(workspaceSnapshot) (referenceProbeSnapshot, *auth.HTTPError) {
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
	owner := buildTestWorkspaceLease(t)
	keyFn := func(epoch uint64) toolsCacheKey {
		return toolsCacheKey{WorkspaceGen: owner.mustSnapshot().generation, Epoch: epoch, Diagnostics: false}
	}

	fl1Entered := make(chan struct{})
	releaseFl1 := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseFl1) }) }
	t.Cleanup(release)

	fl1Done := make(chan error, 1)

	go func() {
		_, err := cache.getOrProbe(context.Background(), owner, false, false, keyFn, func(workspaceSnapshot) (json.RawMessage, bool, error) {
			close(fl1Entered)
			<-releaseFl1
			return json.RawMessage(`{"tools":"stale-v1"}`), true, nil
		})
		fl1Done <- err
	}()

	select {
	case <-fl1Entered:
	case err := <-fl1Done:
		t.Fatalf("fl1 exited before probe barrier: %v", err)
	}

	raw2, err := cache.getOrProbe(context.Background(), owner, false, true, keyFn, func(workspaceSnapshot) (json.RawMessage, bool, error) {
		return json.RawMessage(`{"tools":"fresh-v2"}`), true, nil
	})
	if err != nil {
		t.Fatalf("fl2 failed: %v", err)
	}
	if string(raw2) != `{"tools":"fresh-v2"}` {
		t.Fatalf("unexpected fl2 payload: %s", raw2)
	}

	release()
	if err := <-fl1Done; err != nil {
		t.Fatalf("fl1 failed: %v", err)
	}

	var reProbed atomic.Int32
	warmRaw, err := cache.getOrProbe(context.Background(), owner, false, false, keyFn, func(workspaceSnapshot) (json.RawMessage, bool, error) {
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
	lastDeadline  time.Time
	succeedWrite  bool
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
	w.mu.Lock()
	w.lastDeadline = t
	expired := !t.IsZero() && !t.After(time.Now().Add(50*time.Millisecond))
	if expired {
		w.deadlinePast = true
	}
	w.mu.Unlock()
	if expired {
		w.unblockOnce.Do(func() { close(w.unblockCh) })
	}
	return nil
}
func (w *deadlineBlockingResponseWriter) LastDeadline() time.Time {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.lastDeadline
}
func (w *deadlineBlockingResponseWriter) Write(p []byte) (int, error) {
	w.enterOnce.Do(func() { close(w.writeEntered) })
	<-w.unblockCh
	w.mu.Lock()
	past := w.deadlinePast
	succeed := w.succeedWrite
	w.mu.Unlock()
	if past && !succeed {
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
	t.Cleanup(cancel)
	unbind := sw.BindCancel(ctx)
	defer unbind()

	emitErrCh := make(chan error, 1)
	go func() {
		emitErrCh <- sw.Emit(map[string]any{"type": "progress", "percent": 10})
	}()

	// Wait until Emit is holding sw.mu and blocked inside bw.Write.
	select {
	case <-bw.writeEntered:
	case err := <-emitErrCh:
		t.Fatalf("Emit exited before entering blocked Write: %v", err)
	}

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

// TestInterleavingEventStreamWriterCloseUnblocksStalledWriteWithoutCancel proves that calling
// Close() concurrently while Emit() is blocked inside Write() interrupts the stalled write
// immediately even when no context cancellation occurred beforehand, and leaves the stream
// broken without clearing the expired write deadline.
func TestInterleavingEventStreamWriterCloseUnblocksStalledWriteWithoutCancel(t *testing.T) {
	bw := newDeadlineBlockingResponseWriter()
	req := httptest.NewRequest(http.MethodGet, "/api/run?stream=sse", nil)
	sw := newEventStreamWriterWithTimeout(bw, req, 5*time.Second)

	emitErrCh := make(chan error, 1)
	go func() {
		emitErrCh <- sw.Emit(map[string]any{"type": "progress", "percent": 10})
	}()

	select {
	case <-bw.writeEntered:
	case err := <-emitErrCh:
		t.Fatalf("Emit exited before entering blocked Write: %v", err)
	case <-time.After(1 * time.Second):
		t.Fatal("timed out waiting for Emit to enter Write")
	}

	closeDone := make(chan struct{})
	go func() {
		defer close(closeDone)
		sw.Close()
	}()

	select {
	case err := <-emitErrCh:
		if !errors.Is(err, os.ErrDeadlineExceeded) {
			t.Fatalf("expected deadline error from Close-interrupted write, got %v", err)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("Close did not interrupt stalled Emit write within 1s")
	}

	select {
	case <-closeDone:
	case <-time.After(1 * time.Second):
		t.Fatal("Close did not return within 1s after interrupting stalled write")
	}

	if last := bw.LastDeadline(); last.IsZero() || last.After(time.Now().Add(50*time.Millisecond)) {
		t.Fatalf("expected expired write deadline preserved after broken write, got %v", last)
	}

	if err := sw.Emit(map[string]any{"type": "progress", "percent": 20}); !errors.Is(err, ErrStreamBroken) {
		t.Fatalf("expected ErrStreamBroken after Close-interrupted write, got %v", err)
	}
}

// TestInterleavingEventStreamWriterContendedCloseHealthyWriteResetsDeadline proves that when
// Close() contends on sw.mu and calls Interrupt(), but the in-flight Emit() completes cleanly
// without breaking the stream, Close() resets the write deadline to zero so net/http can flush
// the final chunked terminator cleanly.
func TestInterleavingEventStreamWriterContendedCloseHealthyWriteResetsDeadline(t *testing.T) {
	bw := newDeadlineBlockingResponseWriter()
	bw.succeedWrite = true
	req := httptest.NewRequest(http.MethodGet, "/api/run?stream=sse", nil)
	sw := newEventStreamWriterWithTimeout(bw, req, 5*time.Second)

	emitErrCh := make(chan error, 1)
	go func() {
		emitErrCh <- sw.Emit(map[string]any{"type": "progress", "percent": 10})
	}()

	select {
	case <-bw.writeEntered:
	case err := <-emitErrCh:
		t.Fatalf("Emit exited before entering Write: %v", err)
	case <-time.After(1 * time.Second):
		t.Fatal("timed out waiting for Emit to enter Write")
	}

	closeDone := make(chan struct{})
	go func() {
		defer close(closeDone)
		sw.Close()
	}()

	select {
	case err := <-emitErrCh:
		if err != nil {
			t.Fatalf("expected contended healthy Emit to succeed, got %v", err)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("healthy contended Emit did not finish within 1s")
	}

	select {
	case <-closeDone:
	case <-time.After(1 * time.Second):
		t.Fatal("Close did not return within 1s after healthy contended write")
	}

	if last := bw.LastDeadline(); !last.IsZero() {
		t.Fatalf("expected zero write deadline after healthy contended Close, got %v", last)
	}
}

// TestInterleavingLibraryScanStoreSupersedeAndCloseStrictSerialization verifies that
// starting a second deep scan cancels the first and waits strictly for runner #1 to exit
// before invoking runner #2 (zero concurrent deep runners), and Close() drains cleanly
// while rejecting subsequent StartDeep calls with 503 stopping.
func TestInterleavingLibraryScanStoreSupersedeAndCloseStrictSerialization(t *testing.T) {
	st := newLibraryScanStore()
	owner := buildTestWorkspaceLease(t)

	var activeRunners atomic.Int32
	var maxActive atomic.Int32
	scan1Entered := make(chan struct{})
	scan1SawCancel := make(chan struct{})
	releaseScan1Exit := make(chan struct{})
	scan2Entered := make(chan struct{})
	releaseScan2 := make(chan struct{})

	var release1Once, release2Once sync.Once
	release1 := func() { release1Once.Do(func() { close(releaseScan1Exit) }) }
	release2 := func() { release2Once.Do(func() { close(releaseScan2) }) }
	t.Cleanup(func() {
		release1()
		release2()
		st.Close()
	})

	enter := func() {
		cur := activeRunners.Add(1)
		for {
			prev := maxActive.Load()
			if cur <= prev || maxActive.CompareAndSwap(prev, cur) {
				break
			}
		}
	}

	view1, herr := st.StartDeep(owner, "v1", func(_ context.Context, cancelCh <-chan struct{}, _ func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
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
	scan1ID := view1.ScanID
	<-scan1Entered

	// StartDeep #2 cancels #1 and must NOT invoke runner #2 until runner #1 exits.
	view2, herr := st.StartDeep(owner, "v2", func(_ context.Context, cancelCh <-chan struct{}, _ func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
		enter()
		defer activeRunners.Add(-1)
		close(scan2Entered)
		select {
		case <-releaseScan2:
			return &jobs.LibraryScanPlan{}, &jobs.LibraryScanProgress{Files: 1}, false, nil
		case <-cancelCh:
			return nil, nil, true, nil
		}
	})
	if herr != nil {
		t.Fatalf("StartDeep #2 failed: %v", herr)
	}
	scan2ID := view2.ScanID

	// Runner #1 must observe cancellation while runner #2 is still blocked on <-prevDone.
	<-scan1SawCancel
	select {
	case <-scan2Entered:
		t.Fatal("runner #2 started before superseded runner #1 exited")
	default:
	}

	// Let runner #1 exit -> runner #2 starts now.
	release1()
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

	if _, err := st.StartDeep(owner, "v3", func(context.Context, <-chan struct{}, func(jobs.LibraryScanProgress)) (*jobs.LibraryScanPlan, *jobs.LibraryScanProgress, bool, *ErrorDetail) {
		return nil, nil, false, nil
	}); err == nil || err.Status != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 stopping after Close, got %v", err)
	}
	assertWorkspaceRefs(t, owner.generation, 1)
	if status, err := st.Status(1, scan2ID); err != nil || status.State != "cancelled" {
		t.Fatalf("expected scan2 cancelled after Close, got status=%v err=%v", status, err)
	}
}

// TestInterleavingNativeJobSubmitRejectsWorkspaceSwapDuringPreflight deterministically
// swaps the server workspace generation while handleNativeJobSubmit is inside
// preflight.PrepareSubmission, proving the handler cancels preflight via ws.ctx and
// refuses to submit a stale-generation job with 409 workspace_changed (#2294, #2232).
func TestInterleavingNativeJobSubmitRejectsWorkspaceSwapDuringPreflight(t *testing.T) {
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}

	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0
			})
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	inPrepare := make(chan struct{})
	releasePrepare := make(chan struct{})
	var sawCtxCanceled atomic.Bool

	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{{Op: "info/quick", ToolName: "info_quick", Kind: jobs.KindQuery}},
		prepare: func(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			close(inPrepare)
			<-releasePrepare
			select {
			case <-ctx.Done():
				sawCtxCanceled.Store(true)
			case <-time.After(2 * time.Second):
			}
			// Return a prepared submission even after cancellation to prove handleNativeV1RunOp
			// re-validates isCurrentWorkspace(ws.generation) before calling mgr.Submit.
			return &jobs.PreparedSubmission{
				Op:     req.Op,
				Kind:   jobs.KindQuery,
				Params: req.Params,
			}, nil
		},
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   mgr,
		PreflightEvaluator: pf,
	})
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	defer srv.Close()

	rec := httptest.NewRecorder()
	submitDone := make(chan struct{})
	go func() {
		defer close(submitDone)
		req := desktopJSONRequest(
			context.Background(),
			http.MethodPost,
			"/v1/ops/info/quick",
			[]byte(`{"input":"`+filepath.ToSlash(inFile)+`"}`),
			nil,
		)
		srv.Handler().ServeHTTP(rec, req)
	}()

	<-inPrepare
	// Advance workspace generation while PrepareSubmission is in flight.
	_, _ = srv.UpdateWorkspace(nil, "", true)
	close(releasePrepare)
	<-submitDone

	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "workspace_changed") {
		t.Fatalf("expected 409 workspace_changed after mid-preflight workspace swap, got %d %s", rec.Code, rec.Body.String())
	}
	if !sawCtxCanceled.Load() {
		t.Fatal("expected PrepareSubmission context to be canceled when workspace swapped")
	}
	if got := len(mgr.Summaries("")); got != 0 {
		t.Fatalf("stale-generation job must not be admitted after workspace swap, got %d jobs", got)
	}

	// Second schedule: workspace swaps AFTER PrepareSubmission + ValidateSubmissionAdmission
	// and right before mgr.Submit; workspaceMu.RLock serialization must reject with 409 and 0 jobs.
	pf.prepare = func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
		return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
	}
	srv.onBeforeNativeSubmit = func() {
		_, _ = srv.UpdateWorkspace(nil, "", true)
	}
	rec2 := httptest.NewRecorder()
	req2 := desktopJSONRequest(
		context.Background(),
		http.MethodPost,
		"/v1/ops/info/quick",
		[]byte(`{"input":"`+filepath.ToSlash(inFile)+`"}`),
		nil,
	)
	srv.Handler().ServeHTTP(rec2, req2)
	srv.onBeforeNativeSubmit = nil

	if rec2.Code != http.StatusConflict || !strings.Contains(rec2.Body.String(), "workspace_changed") {
		t.Fatalf("expected 409 workspace_changed on post-preflight pre-submit swap, got %d %s", rec2.Code, rec2.Body.String())
	}
	if got := len(mgr.Summaries("")); got != 0 {
		t.Fatalf("stale-generation job admitted on pre-submit swap: got %d jobs", got)
	}
}

// TestInterleavingApplyAllowedRootsWaitsForResultReaderAndRejectsQueuedAdmission exercises
// the #2232 restart/admission contract with zero sleeps:
//  1. applyAllowedRoots waits for an in-flight result reader on ws.generation before Stop.
//  2. Canceling ctx while a result reader is held defers restart without calling Stop.
//  3. Native submissions queued during restart get 409 workspace_changed before
//     preflight or a lookup against the old job history.
func TestInterleavingApplyAllowedRootsWaitsForResultReaderAndRejectsQueuedAdmission(t *testing.T) {
	newRestartTestServer := func(t *testing.T, onStop func(context.Context) error, resultHandler http.HandlerFunc, nativeWorker ...func(jobs.WorkerRequest, io.Reader, io.Writer, <-chan struct{}) int) (*Server, *jobs.Manager, string) {
		t.Helper()
		tmp := t.TempDir()
		cfgPath := filepath.Join(tmp, "config.toml")
		if err := os.WriteFile(cfgPath, []byte("[server]\nallowed_paths = []\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		upURL, _ := url.Parse("http://127.0.0.1:1") // In-memory transport inside synctest.
		if resultHandler != nil {
			fakeUp := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if r.URL.Path == "/v1/jobs/job-1" {
					resultHandler(w, r)
					return
				}
				if strings.HasPrefix(r.URL.Path, "/v1/ops/") {
					_, _ = w.Write([]byte(`{"id":"job-1"}`)) // Reference reads submit, then read job-1.
					return
				}
				_, _ = w.Write([]byte(`{"jobs":[]}`))
			}))
			t.Cleanup(fakeUp.Close)
			upURL, _ = url.Parse(fakeUp.URL)
		}

		mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
			StateDir: filepath.Join(tmp, "jobs"),
			Allowed:  []string{},
			Spawner: &serverFakeSpawner{handler: func(jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				if len(nativeWorker) != 0 {
					return newServerFakeWorker(nativeWorker[0])
				}
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				})
			}},
		}))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = mgr.Close(context.Background()) })

		pf := &stubPreflightEvaluator{
			ops: []jobs.OperationSpec{{Op: "info/ping", ToolName: "info_ping", Kind: jobs.KindQuery}},
			prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
				return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
			},
		}

		nativeMgr := mgr
		if resultHandler != nil && len(nativeWorker) == 0 {
			nativeMgr = nil // Exercise the upstream terminal read while that listener is still live.
		}
		srv, err := New(Config{
			APIToken:           testDesktopToken,
			UpstreamURL:        upURL,
			UpstreamToken:      "up-token-gen1-abcdefghijklmnopqrstuvwxyz",
			NativeJobManager:   nativeMgr,
			PreflightEvaluator: pf,
			JobServerLifecycle: &JobServerLifecycle{
				Stop: onStop,
				Start: func(context.Context) (*url.URL, string, bool, error) {
					return upURL, "up-token-gen2-abcdefghijklmnopqrstuvwxyz", false, nil
				},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = srv.Close() })
		return srv, mgr, cfgPath
	}

	t.Run("drains-result-reader-before-restart", func(t *testing.T) {
		// #2294 / #2232.9: exercise real reader leases, including native tools with an upstream attached.
		for _, tc := range []struct {
			name, method, path, body string
			wantStatus               int
			wantBody                 string
		}{
			{"mixed-mode-native-tools", "", "", "", http.StatusOK, `"status":"ok"`},
			{"saved-artifact", http.MethodGet, "/api/next/jobs/job-1/report", "", http.StatusNotFound, `"code":"not_found"`},
			{"reference-check", http.MethodPost, "/api/next/references/check", `{"action":"verify","file":"x.fa"}`, http.StatusConflict, "reference is unavailable"},
			{"job-file", http.MethodGet, "/api/next/files/jobs/job-1/" + strings.Repeat("a", 43) + "/view", "", http.StatusNotFound, `"code":"not_found"`},
		} {
			t.Run(tc.name, func(t *testing.T) {
				resultStarted := make(chan struct{})
				releaseResult := make(chan struct{})
				var releaseOnce sync.Once
				releaseReader := func() { releaseOnce.Do(func() { close(releaseResult) }) }
				defer releaseReader()
				var stopCalled atomic.Bool
				var nativeWorker []func(jobs.WorkerRequest, io.Reader, io.Writer, <-chan struct{}) int
				emitProgress := make(chan struct{})
				if tc.name == "mixed-mode-native-tools" {
					nativeWorker = append(nativeWorker, func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
						select {
						case <-emitProgress:
						case <-releaseResult:
							return 1
						}
						fmt.Fprintln(stdout, `{"event":"progress","stage":"probe","step":"mandatory","message":"Checking mandatory tools (1/1)"}`)
						fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"details":{"mandatory":[{"name":"samtools","path":"/tools/samtools","version":"1.24"}]}}}`)
						return 0
					})
				}
				srv, mgr, cfgPath := newRestartTestServer(t, func(context.Context) error {
					stopCalled.Store(true)
					return nil
				}, func(w http.ResponseWriter, r *http.Request) {
					close(resultStarted)
					select {
					case <-releaseResult:
						_, _ = w.Write([]byte(`{"id":"job-1","op":"report/make","status":"succeeded","result":{"outputs":[],"details":{}}}`))
					case <-r.Context().Done():
					}
				}, nativeWorker...)

				generation := srv.currentWorkspaceGen()
				resultRec := httptest.NewRecorder()
				resultDone := make(chan struct{})
				var reqBody []byte
				if tc.body != "" {
					reqBody = []byte(tc.body)
				}
				go func() {
					defer close(resultDone)
					if tc.name == "mixed-mode-native-tools" {
						// Progress is delivered only after checkNextToolsNative acquired its reader lease.
						inventory := srv.checkNextToolsWithProgress(context.Background(), false, func(toolCheckProgress) {
							close(resultStarted)
							<-releaseResult
						})
						writeJSON(resultRec, http.StatusOK, inventory)
						return
					}
					srv.Handler().ServeHTTP(resultRec, desktopJSONRequest(context.Background(), tc.method, tc.path, reqBody, nil))
				}()
				defer func() {
					releaseReader()
					<-resultDone
				}()
				if tc.name == "mixed-mode-native-tools" {
					// Tools consumes live events, not replay: wait for its subscriber before emitting progress.
					deadline := time.Now().Add(5 * time.Second)
					for {
						summaries := mgr.Summaries("")
						if len(summaries) == 1 && mgr.Events().JobSubscriberCount(summaries[0].ID) > 0 {
							break
						}
						if time.Now().After(deadline) {
							releaseReader()
							t.Fatal("timed out waiting for tools subscriber")
						}
						select {
						case <-resultDone:
							t.Fatalf("tools probe returned before subscribing: %d %s", resultRec.Code, resultRec.Body.String())
						default:
							runtime.Gosched()
						}
					}
					close(emitProgress)
				}
				select {
				case <-resultStarted:
				case <-resultDone:
					t.Fatalf("result route returned before reaching upstream: %d %s", resultRec.Code, resultRec.Body.String())
				}

				if tc.name == "mixed-mode-native-tools" {
					// A running native job independently defers restart; settle it so only the reader lease protects the pending probe.
					summaries := mgr.Summaries("")
					if len(summaries) != 1 {
						t.Fatalf("tools jobs = %d, want 1", len(summaries))
					}
					if _, err := mgr.Wait(context.Background(), summaries[0].ID, nextToolsCheckTimeout); err != nil {
						t.Fatal(err)
					}
				}

				waitingOnReader := make(chan uint64, 1)
				srv.onResultReaderWait = func(gen uint64) {
					waitingOnReader <- gen
				}

				outcomeCh := make(chan string, 1)
				restartJoined := make(chan struct{})
				go func() {
					defer close(restartJoined)
					outcomeCh <- srv.applyAllowedRoots(context.Background(), generation, cfgPath)
				}()
				defer func() {
					releaseReader()
					<-restartJoined
				}()

				// Synchronize directly on waitForResultReaders observing active reader count > 0.
				select {
				case waitGen := <-waitingOnReader:
					if waitGen != generation {
						t.Fatalf("waitForResultReaders waited on gen %d, want %d", waitGen, generation)
					}
				case outcome := <-outcomeCh:
					t.Fatalf("restart returned %q before the pending terminal-result read completed", outcome)
				}
				if stopCalled.Load() {
					t.Fatal("applyAllowedRoots stopped upstream while result reader was still active")
				}

				releaseReader()
				<-resultDone
				if resultRec.Code != tc.wantStatus || !strings.Contains(resultRec.Body.String(), tc.wantBody) {
					t.Fatalf("terminal result must be read before restart, got %d %s", resultRec.Code, resultRec.Body.String())
				}
				if got := <-outcomeCh; got != "applied" {
					t.Fatalf("expected applyAllowedRoots=applied after reader released, got %q", got)
				}
				if !stopCalled.Load() {
					t.Fatal("expected lifecycle.Stop to run after result reader drained")
				}
				if srv.currentWorkspaceGen() <= generation {
					t.Fatalf("expected workspace generation to advance after restart")
				}
			})
		}
	})

	t.Run("defers-when-result-reader-blocks-until-cancel", func(t *testing.T) {
		// #2294 / #2232.9: hold a real job-result adapter read, not just the helper lease.
		resultStarted := make(chan struct{})
		releaseResult := make(chan struct{})
		var releaseOnce sync.Once
		releaseReader := func() { releaseOnce.Do(func() { close(releaseResult) }) }
		defer releaseReader()
		var stopCalled atomic.Bool
		srv, _, cfgPath := newRestartTestServer(t, func(context.Context) error {
			stopCalled.Store(true)
			return nil
		}, func(w http.ResponseWriter, r *http.Request) {
			close(resultStarted)
			select {
			case <-releaseResult:
				_, _ = w.Write([]byte(`{"id":"job-1","op":"report/make","status":"succeeded","result":{"outputs":[]}}`))
			case <-r.Context().Done():
			}
		})

		generation := srv.currentWorkspaceGen()
		resultRec := httptest.NewRecorder()
		resultDone := make(chan struct{})
		go func() {
			defer close(resultDone)
			srv.Handler().ServeHTTP(resultRec, desktopJSONRequest(context.Background(), http.MethodGet, "/api/next/jobs/job-1/provenance", nil, nil))
		}()
		select {
		case <-resultStarted:
		case <-resultDone:
			t.Fatalf("job result route returned before reaching upstream: %d %s", resultRec.Code, resultRec.Body.String())
		}

		waitingOnReader := make(chan uint64, 1)
		srv.onResultReaderWait = func(gen uint64) {
			waitingOnReader <- gen
		}

		ctx, cancel := context.WithCancel(context.Background())
		outcomeCh := make(chan string, 1)
		go func() {
			outcomeCh <- srv.applyAllowedRoots(ctx, generation, cfgPath)
		}()

		select {
		case waitGen := <-waitingOnReader:
			if waitGen != generation {
				t.Fatalf("waitForResultReaders waited on gen %d, want %d", waitGen, generation)
			}
		case outcome := <-outcomeCh:
			t.Fatalf("restart returned %q before the pending job-result read completed", outcome)
		}
		cancel()
		if got := <-outcomeCh; got != "deferred" {
			t.Fatalf("expected deferred when canceled during result reader wait, got %q", got)
		}
		if stopCalled.Load() {
			t.Fatal("lifecycle.Stop must not run when result reader drain was deferred")
		}
		if !srv.folderPermissionsPayload(nil, false).RootsRestartRequired {
			t.Fatal("expected rootsRestartRequired=true after deferred restart")
		}
		releaseReader()
		<-resultDone
		if resultRec.Code != http.StatusOK || !strings.Contains(resultRec.Body.String(), `"provenance"`) {
			t.Fatalf("job result must complete against the old listener, got %d %s", resultRec.Code, resultRec.Body.String())
		}
	})

	t.Run("renderer-disconnect-keeps-proxy-admission-until-upstream-returns", func(t *testing.T) {
		// #2294 / #2232.10: a delivered admission may still land upstream after the renderer
		// disconnects, so restart must wait until the upstream call itself returns.
		synctest.Test(t, func(t *testing.T) {
			cfgPath := filepath.Join(t.TempDir(), "config.toml")
			if err := os.WriteFile(cfgPath, []byte("[server]\nallowed_paths = []\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			upURL, _ := url.Parse("http://127.0.0.1:1")
			stopEntered := make(chan struct{})
			srv, err := New(Config{
				APIToken:      testDesktopToken,
				UpstreamURL:   upURL,
				UpstreamToken: "up-token-gen1-abcdefghijklmnopqrstuvwxyz",
				JobServerLifecycle: &JobServerLifecycle{
					Stop: func(context.Context) error { close(stopEntered); return nil },
					Start: func(context.Context) (*url.URL, string, bool, error) {
						return upURL, "up-token-gen2-abcdefghijklmnopqrstuvwxyz", false, nil
					},
				},
			})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			admissionEntered := make(chan struct{})
			upstreamReturn := make(chan struct{})
			var returnOnce sync.Once
			releaseUpstream := func() { returnOnce.Do(func() { close(upstreamReturn) }) }
			defer releaseUpstream()
			srv.upstreamClient = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				if r.Method == http.MethodPost {
					close(admissionEntered)
					<-r.Context().Done() // Renderer disconnected; upstream has not answered yet.
					<-upstreamReturn
					return nil, r.Context().Err()
				}
				return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"jobs":[]}`)), Request: r}, nil
			})}

			generation := srv.currentWorkspaceGen()
			rendererCtx, disconnect := context.WithCancel(context.Background())
			proxyDone := make(chan struct{})
			restartDone := make(chan string, 1)
			defer func() {
				releaseUpstream()
				<-proxyDone
			}()
			go func() {
				defer close(proxyDone)
				srv.Handler().ServeHTTP(httptest.NewRecorder(), desktopJSONRequest(rendererCtx, http.MethodPost, "/v1/ops/info/ping", []byte(`{}`), nil))
			}()
			<-admissionEntered
			go func() { restartDone <- srv.applyAllowedRoots(context.Background(), generation, cfgPath) }()

			disconnect()
			synctest.Wait() // Disconnect handling settles; the upstream call is still in flight.
			select {
			case <-stopEntered:
				t.Fatal("restart stopped the job server before the disconnected admission returned upstream")
			default:
			}
			releaseUpstream()
			<-proxyDone
			if got := <-restartDone; got != "applied" {
				t.Fatalf("restart after upstream admission returned = %q, want applied", got)
			}
		})
	})

	t.Run("queued-native-submit-gets-409-after-restart", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			srv, mgr, cfgPath := newRestartTestServer(t, func(context.Context) error { return nil }, nil)
			// Hold the idle check: restart owns admission, but the captured generation is still current.
			checking, resume := make(chan struct{}), make(chan struct{})
			srv.upstreamClient = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				close(checking)
				<-resume
				return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"jobs":[]}`)), Request: r}, nil
			})}
			ws := acquireTestWorkspace(t, srv).mustSnapshot()
			restartDone := make(chan string, 1)
			go func() { restartDone <- srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath) }()
			select {
			case <-checking:
			case got := <-restartDone:
				t.Fatalf("restart returned %q before checking for active jobs", got)
			}

			// A second generation check after preflight can mask a stale call with the same 409.
			pf := &stubPreflightEvaluator{prepare: func(context.Context, jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
				t.Error("queued operation reached preflight in the old workspace")
				return nil, context.Canceled
			}}
			wf := &stubWorkflowPreflight{batchFn: func(context.Context, map[string]any, bool, string, jobs.PreflightContext) (*jobs.PreparedAnalysisBatch, error) {
				t.Error("queued batch reached preflight in the old workspace")
				return nil, context.Canceled
			}}
			var requests sync.WaitGroup
			queue := func(path, body string, submit func(http.ResponseWriter, *http.Request)) {
				requests.Go(func() {
					rec := httptest.NewRecorder()
					submit(rec, desktopJSONRequest(context.Background(), http.MethodPost, path, []byte(body), nil))
					if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "workspace_changed") {
						t.Errorf("%s: want 409 workspace_changed, got %d %s", path, rec.Code, rec.Body.String())
					}
				})
			}
			queue("/v1/ops/info/ping", `{}`, func(w http.ResponseWriter, r *http.Request) {
				srv.handleNativeV1RunOp(w, r, ws, mgr, pf)
			})
			batch := `{"op":"lineage/y","jobs":[{"id":"11111111-1111-4111-8111-111111111111","params":{"input":"sample.bam","outdir":"out"}}]}`
			queue("/v1/jobs/analysis-batch", batch, func(w http.ResponseWriter, r *http.Request) {
				srv.handleNativeAnalysisBatch(w, r, ws, mgr, wf, true)
			})
			// A lookup before checking the generation would return unknown_job instead.
			queue("/v1/jobs/job-1/alternate-output?check=1", `{"outdir":"out"}`, func(w http.ResponseWriter, r *http.Request) {
				srv.handleNativeAlternateOutput(w, r, ws, mgr, wf, "job-1", true)
			})
			synctest.Wait() // All three handlers are blocked on the old admission gate.
			close(resume)
			requests.Wait()
			if got := <-restartDone; got != "applied" {
				t.Fatalf("expected applyAllowedRoots=applied, got %q", got)
			}
			if got := len(mgr.Summaries("")); got != 0 {
				t.Fatalf("queued stale-generation submissions admitted %d jobs", got)
			}
		})
	})
}

// TestInterleavingBundleLoadCancelsAndDrainsAdmittedRunsAndPreservesGenOnFailure exercises
// #2215 bundle-generation edge cases with zero sleeps: handleBundleLoad sets
// setupContextChanging, refuses new runs on the old generation with 412, cancels and
// drains already-admitted runs before bumping bundleGeneration, and preserves the old
// generation cleanly when loading a replacement bundle fails.
func TestInterleavingBundleLoadCancelsAndDrainsAdmittedRunsAndPreservesGenOnFailure(t *testing.T) {
	t.Run("cancels-and-drains-admitted-run-before-commit", func(t *testing.T) {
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

		snap1, herr := srv.snapshotBundleForRequest(context.Background(), nil)
		if herr != nil {
			t.Fatalf("initial snapshotBundleForRequest: %v", herr)
		}

		runCanceled := make(chan struct{})
		releaseRun := make(chan struct{})
		var cancelOnce sync.Once
		relRun, herr := srv.admitBundleRun(snap1.generation, "run-drain-1", &activeActionRun{}, func() {
			cancelOnce.Do(func() { close(runCanceled) })
		})
		if herr != nil {
			t.Fatalf("admitBundleRun: %v", herr)
		}
		defer relRun()

		srv.RememberPickedBundle(bundle2)
		loadBody, _ := json.Marshal(map[string]string{"path": bundle2})
		loadRec := httptest.NewRecorder()
		loadDone := make(chan struct{})
		go func() {
			defer close(loadDone)
			req := desktopJSONRequest(context.Background(), http.MethodPost, "/api/bundle/load", loadBody, nil)
			srv.Handler().ServeHTTP(loadRec, req)
		}()

		// handleBundleLoad must cancel run-drain-1 while blocking on <-run.done.
		<-runCanceled

		// While draining, new runs on gen1 must be refused with 412 and bundleGeneration must not yet advance.
		if _, aherr := srv.admitBundleRun(snap1.generation, "run-during-switch", &activeActionRun{}, func() {}); aherr == nil || aherr.Status != http.StatusPreconditionFailed {
			t.Fatalf("expected 412 bundleStateStale during drain, got %v", aherr)
		}
		srv.bundleMu.RLock()
		midGen := srv.bundleGeneration
		srv.bundleMu.RUnlock()
		if midGen != snap1.generation {
			t.Fatalf("bundleGeneration bumped prematurely before run drained: got %d want %d", midGen, snap1.generation)
		}

		// Finish draining run-drain-1 -> handleBundleLoad commits gen2.
		close(releaseRun)
		relRun()
		<-loadDone

		if loadRec.Code != http.StatusOK {
			t.Fatalf("expected 200 from /api/bundle/load, got %d: %s", loadRec.Code, loadRec.Body.String())
		}
		snap2, herr := srv.snapshotBundleForRequest(context.Background(), nil)
		if herr != nil || snap2.generation != snap1.generation+1 || snap2.bundleRoot != bundle2 {
			t.Fatalf("expected committed gen2 on bundle2, got snap=%+v err=%v", snap2, herr)
		}
		// Stale gen1 is still rejected after commit; gen2 succeeds.
		if _, aherr := srv.admitBundleRun(snap1.generation, "run-stale-after", &activeActionRun{}, func() {}); aherr == nil || aherr.Status != http.StatusPreconditionFailed {
			t.Fatalf("expected 412 for stale gen1 after commit, got %v", aherr)
		}
		rel2, aherr := srv.admitBundleRun(snap2.generation, "run-gen2", &activeActionRun{}, func() {})
		if aherr != nil {
			t.Fatalf("expected gen2 admitBundleRun to succeed, got %v", aherr)
		}
		rel2()
	})

	t.Run("failed-bundle-load-preserves-generation", func(t *testing.T) {
		tmp := t.TempDir()
		bundle1 := filepath.Join(tmp, "bundle1")
		badBundle := filepath.Join(tmp, "bad-bundle")
		writeMinimalBundleManifest(t, bundle1, "bundle-one")

		srv, err := New(Config{
			APIToken:            testDesktopToken,
			BundleRoot:          bundle1,
			AppSettingsFilePath: filepath.Join(tmp, "settings.json"),
			BundleLoaderFunc: func(context.Context, string) (string, *runner.BundleManifest, error) {
				return "", nil, errors.New("corrupt manifest")
			},
		})
		if err != nil {
			t.Fatalf("New server: %v", err)
		}
		defer srv.Close()

		snapBefore, herr := srv.snapshotBundleForRequest(context.Background(), nil)
		if herr != nil {
			t.Fatalf("initial snapshot: %v", herr)
		}
		srv.RememberPickedBundle(badBundle)
		loadBody, _ := json.Marshal(map[string]string{"path": badBundle})
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/bundle/load", loadBody, nil))
		if rec.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 bundle_load_failed, got %d %s", rec.Code, rec.Body.String())
		}

		snapAfter, herr := srv.snapshotBundleForRequest(context.Background(), nil)
		if herr != nil || snapAfter.generation != snapBefore.generation || snapAfter.bundleRoot != bundle1 {
			t.Fatalf("failed bundle load corrupted generation/root: before=%+v after=%+v err=%v", snapBefore, snapAfter, herr)
		}
		rel, aherr := srv.admitBundleRun(snapBefore.generation, "run-after-fail", &activeActionRun{}, func() {})
		if aherr != nil {
			t.Fatalf("expected gen1 admitBundleRun to still succeed after failed load, got %v", aherr)
		}
		rel()
	})
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestSettingFolderMoveHoldsLockAndRecoversAfterWriteFailure(t *testing.T) {
	for _, tc := range []struct {
		name         string
		failWrite    bool
		forceCopy    bool
		keepSource   bool
		blockRestore bool
	}{
		{name: "locked transfer"},
		{name: "failed save after rename", failWrite: true},
		{name: "failed save after copy", failWrite: true, forceCopy: true},
		{name: "failed save after copy with original in place", failWrite: true, forceCopy: true, keepSource: true},
		{name: "failed restore keeps both copies", failWrite: true, forceCopy: true, blockRestore: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := realServerTempDir(t)
			from, dest := filepath.Join(dir, "old"), filepath.Join(dir, "new")
			cfg := filepath.Join(dir, "config.toml")
			manifest := `{"id":"test","pages":[{"sections":[{"controls":[{"id":"settings","kind":"configEditor","configFile":{"path":"{{usersWorkspace}}/config.toml","format":"toml"},"settings":[{"id":"output","key":"output_directory","kind":"path"}]}]}]}]}`
			var spec runner.BundleManifest
			if err := json.Unmarshal([]byte(manifest), &spec); err != nil {
				t.Fatal(err)
			}
			if err := os.Mkdir(from, 0o755); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(from, "result"), []byte("data"), 0o600); err != nil {
				t.Fatal(err)
			}
			if err := writeConfigTOMLDocAtomically(cfg, map[string]any{"output_directory": from}); err != nil {
				t.Fatal(err)
			}
			srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: dir, WorkspaceDir: dir})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			if tc.forceCopy {
				srv.renameForMove = func(src, dst string) error {
					if dst == dest || tc.keepSource {
						return errors.New("cannot rename across volumes")
					}
					if err := os.Rename(src, dst); err != nil {
						return err
					}
					if tc.blockRestore {
						if err := os.WriteFile(src, []byte("occupied"), 0o600); err != nil {
							t.Fatal(err)
						}
					}
					return nil
				}
			}
			target := WorkspaceMoveTarget{ControlID: "settings", Key: "output_directory", Folder: dest, Expected: map[string]any{"value": from}}
			remaining, err := srv.defaultMoveSettingFolder(t.Context(), dir, &spec, target, func(progress map[string]any) {
				if progress["percent"] != 100 {
					return
				}
				if tc.failWrite {
					if err := os.Rename(cfg, cfg+".saved"); err != nil {
						t.Fatal(err)
					}
					if err := os.Mkdir(cfg, 0o700); err != nil {
						t.Fatal(err)
					}
					return
				}
				_ = auth.WithSettingsFileLockTimeout(cfg, time.Millisecond, func(path string) error {
					t.Error("another writer acquired the config lock during the transfer")
					return writeConfigTOMLDocAtomically(path, map[string]any{target.Key: "other"})
				})
			})
			if (err != nil) != tc.failWrite {
				t.Fatalf("unexpected move result: %v", err)
			}
			want := dest
			if tc.blockRestore {
				if remaining == "" || !strings.Contains(err.Error(), "could not restore folder") {
					t.Fatalf("expected a recovery folder after failed restore: %q, %v", remaining, err)
				}
				if data, err := os.ReadFile(from); err != nil || string(data) != "occupied" {
					t.Fatalf("rollback replaced the new occupant: %v", err)
				}
				if data, err := os.ReadFile(filepath.Join(remaining, "result")); err != nil || string(data) != "data" {
					t.Fatalf("missing recovery data: %v", err)
				}
			} else if tc.failWrite {
				want = from
				if _, statErr := os.Stat(dest); !os.IsNotExist(statErr) {
					t.Errorf("failed save left the destination occupied: %v", statErr)
				}
				if remaining != "" {
					t.Errorf("rollback reported an unexpected recovery folder: %s", remaining)
				}
			}
			if data, err := os.ReadFile(filepath.Join(want, "result")); err != nil || string(data) != "data" {
				t.Fatalf("missing moved data at %s: %v", want, err)
			}
		})
	}
}

func TestWorkspaceMoveRelocatesConcurrentFinishedJob(t *testing.T) {
	dir := t.TempDir()
	bundle := filepath.Join(dir, "bundle")
	writeMinimalBundleManifest(t, bundle, "test")
	from, dest := filepath.Join(dir, "old"), filepath.Join(dir, "new")
	srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: bundle, WorkspaceDir: from})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if _, err := srv.saveBundleStatePatch(bundle, map[string]any{"jobHistory": []any{}}, nil); err != nil {
		t.Fatal(err)
	}
	srv.onBeforeStateWriteAdmit = func() {
		srv.onBeforeStateWriteAdmit = nil
		job := map[string]any{"id": "finished", "path": filepath.Join(from, "result")}
		if _, err := srv.saveBundleStatePatch(bundle, map[string]any{"finishedJob": job}, nil); err != nil {
			t.Fatal(err)
		}
	}
	if _, _, err := srv.defaultMoveWorkspace(t.Context(), bundle, nil, WorkspaceMoveTarget{Folder: dest}, nil); err != nil {
		t.Fatal(err)
	}
	history, _ := srv.readBundleState(bundle)["jobHistory"].([]any)
	if len(history) != 1 {
		t.Fatalf("lost concurrently finished job during move: %v", history)
	}
	job, _ := history[0].(map[string]any)
	if job["id"] != "finished" || job["path"] != filepath.Join(dest, "result") {
		t.Fatalf("expected relocated job, got %v", job)
	}
}

func TestRootPublicationAllowsWorkspaceCheckDuringLibraryMutation(t *testing.T) {
	lib := library.NewService(library.Options{AllowedRoots: []string{realServerTempDir(t)}, RegistryPath: filepath.Join(realServerTempDir(t), "library.json")})
	defer lib.Close()
	srv, err := New(Config{APIToken: testDesktopToken, NativeLibrary: lib})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	gen := srv.currentWorkspaceGen()
	published := make(chan bool, 1)
	swapped := make(chan struct{})
	snap, err := lib.Snapshot(t.Context(), library.SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = lib.RunExternalMutation(t.Context(), snap.Version, library.SnapshotOptions{}, func(library.ExternalMutationContext) error {
		go func() { published <- srv.publishNativeAllowedRootsIfGen(gen, nil) }()
		deadline := time.Now().Add(5 * time.Second)
		for {
			srv.restartStateMu.RLock()
			publishing := srv.hasDynamicBaseAllowed
			srv.restartStateMu.RUnlock()
			if publishing {
				break
			}
			if time.Now().After(deadline) {
				return errors.New("root publication did not reach the library setter")
			}
			runtime.Gosched()
		}
		go func() {
			defer close(swapped)
			_, _ = srv.UpdateWorkspace(nil, "", false)
		}()
		// Wait until a writer is queued or has already advanced the generation.
		for srv.workspaceMu.TryRLock() {
			changed := srv.workspace.generation != gen
			srv.workspaceMu.RUnlock()
			if changed {
				break
			}
			if time.Now().After(deadline) {
				return errors.New("workspace writer did not start")
			}
			runtime.Gosched()
		}
		checked := make(chan bool, 1)
		go func() { checked <- srv.isCurrentWorkspace(gen) }()
		select {
		case current := <-checked:
			if current {
				return errors.New("mutation did not observe the workspace change")
			}
			return nil
		case <-time.After(3 * time.Second):
			return errors.New("workspace check deadlocked with root publication during library mutation")
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case ok := <-published:
		if !ok {
			t.Fatal("root publication did not finish")
		}
	case <-time.After(5 * time.Second):
		t.Fatal("root publication blocked after mutation")
	}
	select {
	case <-swapped:
	case <-time.After(5 * time.Second):
		t.Fatal("workspace swap blocked after mutation")
	}
}

func TestOlderRootPublicationCannotRestoreRemovedRoots(t *testing.T) {
	dir := t.TempDir()
	cfg := filepath.Join(dir, "config.toml")
	srv, err := New(Config{APIToken: testDesktopToken, ConfigFilePath: cfg, ExplicitConfigFile: true})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	mgr := &jobs.Manager{}
	gen := srv.UpdateNativeJobManager(mgr, true)
	if err := os.WriteFile(cfg, []byte("server_allowed_paths = []\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var paused atomic.Bool
	srv.onSettingsDiskRead = func(kind, path string) {
		if kind == "config_toml" && paused.CompareAndSwap(false, true) {
			newGen, err := srv.UpdateWorkspace(nil, "", true)
			if err != nil || !srv.publishNativeAllowedRootsIfGen(newGen, []string{}) {
				t.Fatalf("could not remove roots on new workspace: %v", err)
			}
		}
	}
	srv.publishNativeAllowedRootsIfGen(gen, []string{dir})
	if !paused.Load() {
		t.Fatal("did not exercise the workspace swap")
	}
	if roots := mgr.Allowed(); len(roots) != 0 {
		t.Fatalf("old publication restored removed roots: %v", roots)
	}
}

func TestBundleSwitchCannotOvertakeManagedWorkspacePublication(t *testing.T) {
	mgr := jobserver.NewManager(jobserver.Options{})
	srv, err := New(Config{APIToken: testDesktopToken, JobServerManager: mgr})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	u, _ := url.Parse("http://127.0.0.1:8080")
	addr := &jobserver.Address{BaseURL: u, Token: "old"}
	srv.workspaceMu.RLock()
	done := make(chan error, 1)
	go func() {
		_, err := srv.publishManagedJobServer(mgr, addr, 0)
		done <- err
	}()
	// A pending writer blocks new readers, placing startup at the workspace swap.
	deadline := time.Now().Add(5 * time.Second)
	for srv.workspaceMu.TryRLock() {
		srv.workspaceMu.RUnlock()
		if time.Now().After(deadline) {
			srv.workspaceMu.RUnlock()
			t.Fatal("managed startup did not reach workspace publication")
		}
		runtime.Gosched()
	}
	if srv.bundleMu.TryLock() {
		srv.setupContextChanging = true
		srv.bundleMu.Unlock()
	}
	srv.workspaceMu.RUnlock()
	err = <-done
	if srv.setupContextChanging && acquireTestWorkspace(t, srv).mustSnapshot().upstream != nil {
		t.Fatal("published an old managed address after the bundle switch began")
	}
	if !srv.setupContextChanging && err != nil {
		t.Fatal(err)
	}
}

func TestSubmissionDeadlineDoesNotRetryLocally(t *testing.T) {
	srv, err := New(Config{AppSupportDir: t.TempDir(), APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ws := acquireTestWorkspace(t, srv).mustSnapshot()
	ws.upstream, _ = url.Parse("http://127.0.0.1:8080")
	var submitted string
	srv.upstreamClient = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		submitted = r.Header.Get("X-WGSE-Job-ID")
		return nil, context.DeadlineExceeded
	})}
	_, handled, err := srv.dispatchServerOperation(t.Context(), ws, "test", nil, false, nil, "", nil, func(map[string]any) {})
	var unknown *jobStatusUnknownError
	if !handled || !errors.As(err, &unknown) || submitted == "" || unknown.jobID != submitted {
		t.Fatalf("handled=%v, err=%v; want unknown status for submitted job %q", handled, err, submitted)
	}
}

func TestWorkspaceMoveReportsConfigReadFailure(t *testing.T) {
	base := t.TempDir()
	from, dest := filepath.Join(base, "old"), filepath.Join(base, "new")
	if err := os.MkdirAll(filepath.Join(from, "config.toml"), 0700); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: from})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	actual, _, err := srv.defaultMoveWorkspace(t.Context(), "", nil, WorkspaceMoveTarget{Folder: dest}, nil)
	if err == nil {
		t.Fatal("config rewrite failure reported success")
	}
	if actual != "" {
		t.Fatalf("move should roll back, got %q", actual)
	}
	if _, err := os.Stat(from); err != nil {
		t.Fatalf("original workspace not restored: %v", err)
	}
}

func TestWorkspaceMoveReportsSettingsSaveFailure(t *testing.T) {
	base := t.TempDir()
	from, dest := filepath.Join(base, "old"), filepath.Join(base, "new")
	support := filepath.Join(base, "support")
	if err := os.MkdirAll(from, 0700); err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: from, AppSupportDir: support, AppSettingsFilePath: filepath.Join(support, "settings.json")})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if err := os.RemoveAll(support); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(support, []byte("not a directory"), 0600); err != nil {
		t.Fatal(err)
	}
	actual, _, err := srv.defaultMoveWorkspace(t.Context(), filepath.Join(base, "bundle"), nil, WorkspaceMoveTarget{Folder: dest}, nil)
	if err == nil || actual != dest {
		t.Fatalf("settings failure must report actual destination: actual=%q err=%v", actual, err)
	}
}

func TestWorkspaceMoveRouteReportsLocationAndSuccessfulPersistenceRetry(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("real cross-device move uses /dev/shm")
	}
	for _, repair := range []bool{false, true} {
		t.Run(fmt.Sprint(repair), func(t *testing.T) {
			base := t.TempDir()
			bundle := filepath.Join(base, "bundle")
			writeMinimalBundleManifest(t, bundle, "test")
			from := filepath.Join(base, "old")
			if err := os.Mkdir(from, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(from, "data"), []byte("saved"), 0600); err != nil {
				t.Fatal(err)
			}
			parent, err := os.MkdirTemp("/dev/shm", "wgse-move-")
			if err != nil {
				t.Skipf("cross-device fixture unavailable: %v", err)
			}
			defer os.RemoveAll(parent)
			dest := filepath.Join(parent, "new")
			settings := filepath.Join(base, "settings.json")
			srv, err := New(Config{APIToken: testDesktopToken, BundleRoot: bundle, WorkspaceDir: from, AppSettingsFilePath: settings})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			if err := os.Mkdir(settings, 0700); err != nil {
				t.Fatal(err)
			}
			retries := 0
			srv.onBeforeWorkspaceLocationRetry = func() {
				retries++
				if repair {
					if err := os.Remove(settings); err != nil {
						t.Fatal(err)
					}
				}
			}
			body, _ := json.Marshal(map[string]any{"folder": dest})
			rec := httptest.NewRecorder()
			srv.Handler().ServeHTTP(rec, desktopJSONRequest(t.Context(), http.MethodPost, "/api/workspace-location/move", body, nil))
			var terminal map[string]any
			for _, line := range strings.Split(strings.TrimSpace(rec.Body.String()), "\n") {
				var ev map[string]any
				if err := json.Unmarshal([]byte(line), &ev); err != nil {
					t.Fatal(err)
				}
				if ev["type"] == "error" || ev["type"] == "complete" {
					terminal = ev
				}
			}
			if retries != 1 {
				t.Fatalf("persistence retry count=%d: %s", retries, rec.Body)
			}
			if terminal["workspacePath"] != dest {
				t.Errorf("missing actual workspace: %v", terminal)
			}
			remaining, ok := terminal["remainingSource"].(string)
			if !ok || remaining == "" {
				t.Fatalf("missing recovery source: %v", terminal)
			}
			if raw, err := os.ReadFile(filepath.Join(remaining, "data")); err != nil || string(raw) != "saved" {
				t.Fatalf("recovery source: %q %v", raw, err)
			}
			if srv.activeWorkspaceDir() != dest {
				t.Errorf("live workspace did not adopt destination: %s", srv.activeWorkspaceDir())
			}
			if repair {
				doc, unreadable, err := readAppSettingsFile(settings)
				if err != nil || unreadable {
					t.Fatalf("saved settings unreadable: %v", err)
				}
				locations, ok := doc["usersWorkspaces"].(map[string]any)
				if !ok || locations["test"] != dest {
					t.Errorf("retry did not persist location: %v", doc)
				}
				if terminal["type"] != "complete" {
					t.Errorf("successful retry reported failure: %v", terminal)
				}
			} else {
				if terminal["type"] != "error" || !strings.Contains(terminal["error"].(string), "Moved workspace") {
					t.Errorf("move error must say files moved: %v", terminal)
				}
				if !strings.Contains(terminal["error"].(string), "The original folder was kept at "+remaining+".") {
					t.Errorf("move error must disclose the recovery folder: %v", terminal)
				}
			}
		})
	}
}

func TestSourceRemovalDuringLibraryImportAllowsWorkspacePublication(t *testing.T) {
	srv, ts, mgr, verificationID := startVerifiedSourceRemoval(t)
	owner := testWorkspaceLease(t, srv.workspace)
	ws := owner.mustSnapshot()
	body, err := json.Marshal(map[string]any{"verification_job_id": verificationID, "confirmed": true})
	if err != nil {
		t.Fatal(err)
	}
	req := desktopJSONRequest(t.Context(), http.MethodPost, "/v1/ops/bam/remove-source", body, nil)
	rec := httptest.NewRecorder()
	removed := make(chan struct{})
	published := make(chan struct{})
	if mgr.HasActiveJobs() {
		t.Fatal("verification still active")
	}
	snap, err := ws.nativeLibrary.Snapshot(t.Context(), library.SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	// Reproduce the import callback's generation check with scanMu held.
	// Returning on failure releases scanMu so even a deadlock can be reported.
	_, err = ws.nativeLibrary.RunExternalMutation(t.Context(), snap.Version, library.SnapshotOptions{}, func(library.ExternalMutationContext) error {
		go func() {
			defer close(removed)
			srv.handleNativeV1RunOp(rec, req, ws, mgr, srv.preflight)
		}()
		// Submit reserves the removal before checking the source paths. It
		// cannot pass that check until this callback releases scanMu.
		deadline := time.Now().Add(5 * time.Second)
		for !mgr.HasActiveJobs() {
			select {
			case <-removed:
				return fmt.Errorf("removal returned before library check: %d %s", rec.Code, rec.Body.String())
			default:
			}
			if time.Now().After(deadline) {
				return errors.New("source removal did not reach Submit")
			}
			runtime.Gosched()
		}
		// Submit is parked inside CheckRemoveSource. Neither acquisition nor
		// release should need a workspace writer, even with another reader.
		srv.workspaceMu.RLock()
		acquired := make(chan error, 1)
		go func() {
			lease, err := srv.acquireWorkspace()
			if err == nil {
				lease.Release()
			}
			acquired <- err
		}()
		select {
		case err := <-acquired:
			srv.workspaceMu.RUnlock()
			if err != nil {
				return err
			}
		case <-time.After(3 * time.Second):
			srv.workspaceMu.RUnlock()
			return errors.New("workspace lease blocked behind a reader during source removal")
		}
		// Keep the writer queued until TryRLock observes writer preference.
		srv.workspaceMu.RLock()
		go func() {
			defer close(published)
			_, _ = srv.UpdateWorkspace(nil, "", false)
		}()
		for srv.workspaceMu.TryRLock() {
			srv.workspaceMu.RUnlock()
			if time.Now().After(deadline) {
				srv.workspaceMu.RUnlock()
				return errors.New("workspace writer did not queue")
			}
			runtime.Gosched()
		}
		srv.workspaceMu.RUnlock()
		checked := make(chan bool, 1)
		go func() { checked <- srv.isCurrentWorkspace(ws.generation) }()
		select {
		case current := <-checked:
			if current {
				return errors.New("import did not observe the workspace change")
			}
			return nil
		case <-time.After(3 * time.Second):
			return errors.New("library import deadlocked with source removal and workspace publication")
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, done := range []chan struct{}{published, removed} {
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("publication or source removal did not finish")
		}
	}
	if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "workspace_changed") {
		t.Fatalf("stale removal: want 409 workspace_changed, got %d %s", rec.Code, rec.Body.String())
	}
	if got := len(mgr.Summaries("")); got != 2 {
		t.Fatalf("want only conversion and verification jobs, got %d", got)
	}
	if mgr.HasActiveJobs() {
		t.Fatal("stale removal left an active job")
	}
	// Retry against the current workspace with the same verification. A
	// leaked removal reservation would block this submission.
	status, retry := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/remove-source?wait=5",
		map[string]any{"verification_job_id": verificationID, "confirmed": true},
		map[string]string{auth.APITokenHeader: testDesktopToken})
	if status != http.StatusOK || retry["status"] != "succeeded" {
		t.Fatalf("retry after workspace change: got %d %v", status, retry)
	}
}
