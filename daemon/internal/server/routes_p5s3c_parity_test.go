package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

func TestViewerReferenceResolver_NonExecutableShellAndPythonBinOnPath(t *testing.T) {
	t.Parallel()
	if runtime.GOOS == "windows" {
		t.Skip("POSIX non-executable .sh permission test")
	}
	tmp := t.TempDir()
	bundleRoot := filepath.Join(tmp, "bundle")
	posixScripts := filepath.Join(bundleRoot, "scripts", "posix")
	fakePyEnvBin := filepath.Join(tmp, "fake-pixi-env", "bin")
	if err := os.MkdirAll(posixScripts, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(fakePyEnvBin, 0o755); err != nil {
		t.Fatal(err)
	}

	// Put a custom tool ONLY inside fakePyEnvBin (not on host PATH) and a fake python executable beside it.
	fakePy := filepath.Join(fakePyEnvBin, "python")
	if err := os.WriteFile(fakePy, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	fakeTool := filepath.Join(fakePyEnvBin, "wgse-fake-samtools-probe")
	if err := os.WriteFile(fakeTool, []byte("#!/bin/sh\nprintf 'found-from-python-bin'\n"), 0o755); err != nil {
		t.Fatal(err)
	}

	// Deliberately mode 0644 (NOT +x), matching checked-in gui/examples/WGSExtract/scripts/posix/viewer-reference.sh!
	viewerRefScript := filepath.Join(posixScripts, "viewer-reference.sh")
	scriptBody := "#!/bin/sh\nset -eu\nval=\"$(wgse-fake-samtools-probe)\"\nprintf '{\"fasta\":\"/tmp/%s.fa\",\"locus\":\"chr1:1-100\"}\\n' \"$val\"\n"
	if err := os.WriteFile(viewerRefScript, []byte(scriptBody), 0o644); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		BundleRoot:       bundleRoot,
		WorkspaceDir:     tmp,
		PythonExecutable: fakePy,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	resolver := srv.viewerReferenceResolver(bundleRoot)
	res, err := resolver(context.Background(), []string{"--track", "/tmp/sample.cram"})
	if err != nil {
		t.Fatalf("expected non-executable 0644 viewer-reference.sh with --python bin on PATH to succeed, got: %v", err)
	}
	if res == nil || res.Fasta != "/tmp/found-from-python-bin.fa" || res.Locus != "chr1:1-100" {
		t.Fatalf("unexpected reference result: %+v", res)
	}

	// When scripts/viewer_reference.py exists alongside Config.PythonExecutable, wgsextractd invokes
	// PythonExecutable directly (skipping run-wgsextract-env.sh) with PythonExecutable's bin dir on PATH.
	directFakePy := filepath.Join(fakePyEnvBin, "python")
	directPyBody := "#!/bin/sh\nset -eu\nscript=\"$1\"\nshift\nval=\"$(wgse-fake-samtools-probe)\"\nprintf '{\"fasta\":\"/tmp/direct-%s-%s.fa\",\"locus\":\"chr1:50126693-50126792\"}\\n' \"$(basename \"$script\")\" \"$val\"\n"
	if err := os.WriteFile(directFakePy, []byte(directPyBody), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleRoot, "scripts", "viewer_reference.py"), []byte("# stub\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	directRes, err := resolver(context.Background(), []string{"byron.cram", "config.toml"})
	if err != nil {
		t.Fatalf("expected direct viewer_reference.py invocation with --python to succeed, got: %v", err)
	}
	if directRes == nil || directRes.Fasta != "/tmp/direct-viewer_reference.py-found-from-python-bin.fa" || directRes.Locus != "chr1:50126693-50126792" {
		t.Fatalf("unexpected direct viewer_reference.py result: %+v", directRes)
	}
}

func TestNextSettingsParityAndWorkingCopiesRoutes(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	bundleRoot := filepath.Join(tmp, "bundle")
	if err := os.MkdirAll(bundleRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	manifestJSON := `{"id":"wgs-extract","version":"0.16.1","displayName":"WGS Extract","pages":[]}`
	if err := os.WriteFile(filepath.Join(bundleRoot, "manifest.json"), []byte(manifestJSON), 0o644); err != nil {
		t.Fatal(err)
	}
	cfgPath := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("server_allowed_paths = []\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	jobsDir := filepath.Join(tmp, "jobs")
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:    jobsDir,
		ConfigPath: cfgPath,
		Allowed:    []string{tmp},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pref := &stubServerQueryPreflight{}
	resourcesDir := filepath.Join("..", "..", "..", "gui", "resources")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		BundleRoot:         bundleRoot,
		WorkspaceDir:       tmp,
		ConfigFilePath:     cfgPath,
		RepoResourcesDir:   resourcesDir,
		NativeJobManager:   mgr,
		PreflightEvaluator: pref,
		PreflightAllowed:   []string{tmp},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Hold settings after its bundle snapshot, then commit a real bundle switch.
	// The delayed response must not pair A's fields with B's generation (#2215).
	srv.bundleMu.RLock()
	initialGen := srv.bundleGeneration
	srv.bundleMu.RUnlock()
	readEntered := make(chan struct{})
	releaseRead := make(chan struct{})
	var readOnce, releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseRead) }) }
	srv.onSettingsDiskRead = func(kind, _ string) {
		if kind == "config_toml" {
			readOnce.Do(func() {
				close(readEntered)
				<-releaseRead
			})
		}
	}
	settingsRec := httptest.NewRecorder()
	settingsDone := make(chan struct{})
	go func() {
		defer close(settingsDone)
		srv.Handler().ServeHTTP(settingsRec, desktopJSONRequest(context.Background(), http.MethodPost, "/api/next/settings", []byte(`{}`), nil))
	}()
	defer func() {
		release()
		<-settingsDone
	}()
	select {
	case <-readEntered:
	case <-settingsDone:
		t.Fatalf("settings returned before disk-read barrier: %d %s", settingsRec.Code, settingsRec.Body.String())
	}
	replacement := filepath.Join(tmp, "replacement")
	writeMinimalBundleManifest(t, replacement, "replacement")
	srv.RememberPickedBundle(replacement)
	resp, switched := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/bundle/load", map[string]any{"path": replacement}, headers)
	srv.bundleMu.RLock()
	replacementGen := srv.bundleGeneration
	srv.bundleMu.RUnlock()
	if resp.StatusCode != http.StatusOK || replacementGen <= initialGen {
		t.Fatalf("bundle switch failed to advance generation: %d %+v", resp.StatusCode, switched)
	}
	release()
	<-settingsDone
	var payload map[string]any
	if err := json.Unmarshal(settingsRec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if settingsRec.Code != http.StatusOK {
		t.Fatalf("POST /api/next/settings status=%d body=%+v", settingsRec.Code, payload)
	}
	if payload["bundleGeneration"] != float64(initialGen) || payload["bundleWorkspace"] != bundleRoot {
		t.Fatalf("delayed settings mixed bundle snapshots: generation=%v root=%v, want %d %s", payload["bundleGeneration"], payload["bundleWorkspace"], initialGen, bundleRoot)
	}
	values, _ := payload["values"].(map[string]any)
	if values["keep_awake"] != false || values["atomic_outputs"] != false {
		t.Fatalf("expected default keep_awake=false and atomic_outputs=false, got %+v", values)
	}
	if values["working_copies"] != "auto" {
		t.Fatalf("expected default working_copies=auto, got %+v", values)
	}
	for _, labelKey := range []string{"workingCopyLabels", "jobHistoryLabels", "setupLabels", "parityLabels"} {
		m, ok := payload[labelKey].(map[string]any)
		if !ok || len(m) == 0 {
			t.Fatalf("expected non-empty %s in /api/next/settings response, got %T %+v", labelKey, payload[labelKey], payload[labelKey])
		}
	}
	if payload["bundleVersion"] != "0.16.1" {
		t.Fatalf("expected bundleVersion=0.16.1, got %v", payload["bundleVersion"])
	}

	// 2. GET /api/next/working-copies and DELETE /api/next/working-copies/{id} route natively.
	resp, wcList := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/api/next/working-copies", nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/working-copies status=%d body=%+v", resp.StatusCode, wcList)
	}
	if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "WorkingCopies", decodeJSONUseNumber(t, wcList)); err != nil {
		t.Fatal(err)
	}
	wcID := strings.Repeat("a", 64)
	resp, wcDel := doJSON(t, ts.Client(), http.MethodDelete, ts.URL+"/api/next/working-copies/"+wcID, nil, headers)
	if resp.StatusCode != http.StatusOK || pref.removedID != wcID {
		t.Fatalf("DELETE /api/next/working-copies/{id} status=%d removedID=%q body=%+v", resp.StatusCode, pref.removedID, wcDel)
	}

	// Unauthenticated working-copies request rejected with 401.
	resp, _ = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/api/next/working-copies", nil, nil)
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token on /api/next/working-copies, got %d", resp.StatusCode)
	}
}

func TestPathPickBrowserModeFallbackAndSelection(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "allowed")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	sampleFile := filepath.Join(allowedDir, "sample.toml")
	if err := os.WriteFile(sampleFile, []byte("k = 1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
		BrowseRoots:  []string{allowedDir},
		RegistryPath: filepath.Join(tmp, "library.json"),
	})
	srv, err := New(Config{
		APIToken:      testDesktopToken,
		WorkspaceDir:  tmp,
		NativeLibrary: libSvc,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// Initial call without native picker returns {"kind":"file","picker":"browse"}.
	resp, payload := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "file"}, headers)
	if resp.StatusCode != http.StatusOK || payload["picker"] != "browse" || payload["kind"] != "file" {
		t.Fatalf("unexpected browse fallback: %d %+v", resp.StatusCode, payload)
	}

	// Manual-only folder returns {"kind":"directory","picker":"manual"}.
	resp, payload = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "folder", "manualOnly": true}, headers)
	if resp.StatusCode != http.StatusOK || payload["picker"] != "manual" || payload["kind"] != "directory" {
		t.Fatalf("unexpected manual fallback: %d %+v", resp.StatusCode, payload)
	}

	// Query /v1/browse to get the root hash, then post selection back to /api/path/pick.
	resp, browse := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/browse?picker=1&files=all", nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/browse?picker=1 status=%d", resp.StatusCode)
	}
	entriesBytes, _ := json.Marshal(browse["entries"])
	var entries []struct {
		Root string `json:"root"`
	}
	_ = json.Unmarshal(entriesBytes, &entries)
	if len(entries) != 1 {
		t.Fatalf("expected 1 browse root, got %+v", entries)
	}
	resp, picked := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{
		"kind":      "file",
		"selection": map[string]any{"root": entries[0].Root, "path": "sample.toml"},
	}, headers)
	if resp.StatusCode != http.StatusOK || picked["path"] != sampleFile || picked["cancelled"] != false {
		t.Fatalf("unexpected picked response: %d %+v", resp.StatusCode, picked)
	}

	// Path traversal selection is refused with 403.
	resp, _ = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{
		"kind":      "file",
		"selection": map[string]any{"root": entries[0].Root, "path": "../escape.toml"},
	}, headers)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for traversal selection, got %d", resp.StatusCode)
	}
}

func TestPathPickManualWithoutBrowseBackend(t *testing.T) {
	srv, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	dir := t.TempDir()
	resp, body := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/path/pick", map[string]any{"kind": "directory", "newRoot": true, "selection": dir}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || body["path"] != dir {
		t.Fatalf("manual selection: status=%d body=%v", resp.StatusCode, body)
	}
}

func TestOverlayTracksPreserveDistinctCase(t *testing.T) {
	dir := t.TempDir()
	for _, name := range []string{"Sample.bed", "sample.bed"} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(name), 0600); err != nil {
			t.Fatal(err)
		}
	}
	a, _ := os.Stat(filepath.Join(dir, "Sample.bed"))
	b, _ := os.Stat(filepath.Join(dir, "sample.bed"))
	if os.SameFile(a, b) {
		t.Skip("case-insensitive filesystem")
	}
	tracks := collectOverlayTracksInDir(dir, map[string][]string{}, nil)
	if len(tracks) != 2 {
		t.Fatalf("distinct case-sensitive tracks: got %d want 2", len(tracks))
	}
}

func TestOverlayTracksDeduplicateCaseAliasesByFileIdentity(t *testing.T) {
	root := t.TempDir()
	dir := filepath.Join(root, "tracks")
	alias := filepath.Join(root, "TRACKS")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "sample.bed"), []byte("track"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(alias); os.IsNotExist(err) {
		if err := os.Symlink(dir, alias); err != nil {
			if runtime.GOOS == "windows" {
				t.Skipf("symlinks unavailable: %v", err)
			}
			t.Fatal(err)
		}
	}
	seen := map[string][]string{}
	tracks := collectOverlayTracksInDir(dir, seen, nil)
	tracks = collectOverlayTracksInDir(alias, seen, tracks)
	if len(tracks) != 1 {
		t.Fatalf("same overlay through case aliases listed %d times", len(tracks))
	}
}
