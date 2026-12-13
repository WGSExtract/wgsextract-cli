package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

type stubParityPreflight struct {
	mu                 sync.Mutex
	downloadCalls      []map[string]any
	downloadErr        error
	downloadReviewPlan map[string]any
	downloadSub        *jobs.PreparedSubmission

	scanQuickCalls  []jobs.LibraryScanRequest
	scanQuickRes    *jobs.LibraryScanQuickResult
	scanValidateErr error
	importCalls     []jobs.LibraryImportRequest
	importRes       map[string]any
	importErr       error

	prepareFn func(req jobs.PrepareRequest) (*jobs.PreparedSubmission, error)
}

func (s *stubParityPreflight) ListOperations(_ context.Context, _ jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return nil, nil
}

func (s *stubParityPreflight) DescribeOperation(_ context.Context, opName string, _ jobs.PreflightContext) (map[string]any, error) {
	return map[string]any{"op": opName}, nil
}

func (s *stubParityPreflight) Estimate(_ context.Context, _ jobs.EstimateRequest) (map[string]any, error) {
	return map[string]any{"ready": true}, nil
}

func (s *stubParityPreflight) PrepareSubmission(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	if s.prepareFn != nil {
		return s.prepareFn(req)
	}
	deletes := req.Op == jobs.RemoveSourceOp || req.Op == jobs.ReferenceRemovalOp
	return &jobs.PreparedSubmission{
		Op:      req.Op,
		Kind:    jobs.KindJob,
		Params:  req.Params,
		Deletes: deletes,
	}, nil
}

func (s *stubParityPreflight) PreparePublicDownload(_ context.Context, body map[string]any, _ jobs.PreflightContext) (*jobs.PublicDownloadResult, error) {
	s.mu.Lock()
	s.downloadCalls = append(s.downloadCalls, body)
	err := s.downloadErr
	plan := s.downloadReviewPlan
	sub := s.downloadSub
	s.mu.Unlock()
	if err != nil {
		return nil, err
	}
	if _, hasPlan := body["plan"]; !hasPlan {
		return &jobs.PublicDownloadResult{Review: true, Plan: plan}, nil
	}
	if planStr, _ := plan["plan"].(string); planStr != "" && body["plan"] != planStr {
		return nil, &jobs.RequestError{Status: http.StatusConflict, Code: "download_plan_changed", Message: "Review the download again."}
	}
	return &jobs.PublicDownloadResult{Review: false, Plan: plan, Submission: sub}, nil
}

func (s *stubParityPreflight) LibraryScanQuick(_ context.Context, req jobs.LibraryScanRequest) (*jobs.LibraryScanQuickResult, error) {
	s.mu.Lock()
	s.scanQuickCalls = append(s.scanQuickCalls, req)
	res := s.scanQuickRes
	s.mu.Unlock()
	return res, nil
}

func (s *stubParityPreflight) LibraryScanValidate(_ context.Context, _ jobs.LibraryScanRequest) error {
	return s.scanValidateErr
}

func (s *stubParityPreflight) LibraryImport(_ context.Context, req jobs.LibraryImportRequest) (map[string]any, error) {
	s.mu.Lock()
	s.importCalls = append(s.importCalls, req)
	res := s.importRes
	err := s.importErr
	s.mu.Unlock()
	if err != nil {
		return nil, err
	}
	return res, nil
}

type fakeJSONWorker struct {
	stdin  *io.PipeWriter
	stdout *io.PipeReader
	done   chan struct{}
}

func (w *fakeJSONWorker) PID() int                      { return 4242 }
func (w *fakeJSONWorker) Stdin() io.WriteCloser         { return w.stdin }
func (w *fakeJSONWorker) Stdout() io.ReadCloser         { return w.stdout }
func (w *fakeJSONWorker) Wait() (int, string, error) {
	<-w.done
	return 0, "", nil
}
func (w *fakeJSONWorker) Terminate(_ context.Context, _ time.Duration) error { return nil }

type recordingWorkerSpawner struct {
	mu       sync.Mutex
	requests []map[string]any
	handler  func(req map[string]any) map[string]any
}

func (sp *recordingWorkerSpawner) Spawn(_ context.Context, _ jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer outW.Close()
		defer inR.Close()
		dec := json.NewDecoder(inR)
		var req map[string]any
		if err := dec.Decode(&req); err != nil {
			return
		}
		sp.mu.Lock()
		sp.requests = append(sp.requests, req)
		fn := sp.handler
		sp.mu.Unlock()
		result := map[string]any{"status": "ok"}
		if fn != nil {
			result = fn(req)
		}
		line, _ := json.Marshal(map[string]any{"event": "result", "result": result})
		_, _ = outW.Write(append(line, '\n'))
	}()
	return &fakeJSONWorker{stdin: inW, stdout: outR, done: done}, nil
}

func startParityTestServer(
	t *testing.T,
	preflight jobs.PreflightEvaluator,
	spawner jobs.WorkerSpawner,
	allowed []string,
	mgRoot string,
	networkMode *string,
	allowDestructive bool,
	allowRefRemoval bool,
) (*Server, *httptest.Server, string, *jobs.Manager, *library.Service) {
	t.Helper()
	stateDir := t.TempDir()
	mgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir:           filepath.Join(stateDir, "jobs"),
		Allowed:           allowed,
		Spawner:           spawner,
		DesktopDataDir:    filepath.Join(stateDir, "desktop"),
		ServerActivityDir: filepath.Join(stateDir, "activity"),
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	t.Cleanup(func() { _ = mgr.Close(context.Background()) })

	lib := library.NewService(library.Options{
		AllowedRoots:     allowed,
		MyGenomesRoot:    mgRoot,
		RegistryPath:     filepath.Join(stateDir, "library.json"),
		AllowDestructive: allowDestructive,
	})

	crypto := fastTestPasswordCrypto()
	pwHash, err := crypto.HashPassword("parity-secret-pw")
	if err != nil {
		t.Fatal(err)
	}

	var netFn func() string
	if networkMode != nil {
		netFn = func() string { return *networkMode }
	}
	srv, err := New(Config{
		APIToken:              testDesktopToken,
		NativeJobManager:      mgr,
		NativeLibrary:         lib,
		PreflightEvaluator:    preflight,
		PreflightAllowed:      allowed,
		AllowDestructive:      allowDestructive,
		AllowReferenceRemoval: allowRefRemoval,
		EffectiveNetworkMode:  netFn,
		RemotePasswordHash:    pwHash,
		PasswordCrypto:        &crypto,
		SessionsFilePath:      filepath.Join(stateDir, "sessions.json"),
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })

	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	u, _ := url.Parse(ts.URL)
	var port int
	_, _ = fmt.Sscanf(u.Port(), "%d", &port)
	srv.SetListenPort(port)

	// Also spin up a remote-tagged test server sharing the exact same handler to test remote 403!
	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	t.Cleanup(remoteTS.Close)

	// Enable remote access and mint a valid remote session cookie.
	srv.inMemoryRemoteMu.Lock()
	srv.inMemoryRemote.Enabled = true
	srv.inMemoryRemote.PasswordHash = pwHash
	srv.inMemoryRemoteMu.Unlock()

	loginResp, err := http.Post(remoteTS.URL+"/api/remote-access/login", "application/json", strings.NewReader(`{"password":"parity-secret-pw"}`))
	if err != nil || loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login failed: err=%v status=%v", err, loginResp)
	}
	var cookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			cookie = c.Name + "=" + c.Value
		}
	}
	_ = loginResp.Body.Close()
	if cookie == "" {
		t.Fatal("missing remote session cookie")
	}

	return srv, ts, remoteTS.URL + "|" + cookie, mgr, lib
}

func doParityRequest(t *testing.T, method, targetURL string, body any, headers map[string]string) (int, map[string]any) {
	t.Helper()
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		reader = strings.NewReader(string(raw))
	}
	req, err := http.NewRequest(method, targetURL, reader)
	if err != nil {
		t.Fatal(err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, targetURL, err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var parsed map[string]any
	_ = json.Unmarshal(raw, &parsed)
	return resp.StatusCode, parsed
}

func TestNativePublicDownloadsReviewLaunchOfflineAndRemote403(t *testing.T) {
	allowedDir := t.TempDir()
	planDigest := strings.Repeat("a", 64)
	spawner := &recordingWorkerSpawner{}
	netMode := "full"

	stub := &stubParityPreflight{
		downloadReviewPlan: map[string]any{
			"kind":    "public-download",
			"plan":    planDigest,
			"origins": []string{"https://example.org"},
			"files":   []string{"hs38.fa.gz"},
			"folders": []string{allowedDir},
		},
		downloadSub: &jobs.PreparedSubmission{
			Op:                   "health/pgs",
			Kind:                 jobs.KindJob,
			Params:               map[string]any{"outdir": allowedDir, "download": true, "network": "full"},
			Outdir:               allowedDir,
			WriteFolders:         []string{allowedDir},
			ApprovedDownloadPlan: &planDigest,
		},
	}

	_, ts, remoteSpec, mgr, _ := startParityTestServer(t, stub, spawner, []string{allowedDir}, "", &netMode, false, false)
	remoteURL, remoteCookie, _ := strings.Cut(remoteSpec, "|")
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Remote session MUST be refused with 403 bad_host.
	st, body := doParityRequest(t, http.MethodPost, remoteURL+"/v1/downloads",
		map[string]any{"kind": "reference", "id": "hs38"},
		map[string]string{"Cookie": remoteCookie})
	if st != http.StatusForbidden {
		t.Fatalf("remote POST /v1/downloads: got %d %v, want 403", st, body)
	}

	// 2. Review returns 200 with plan.
	st, plan := doParityRequest(t, http.MethodPost, ts.URL+"/v1/downloads",
		map[string]any{"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir}},
		desktopHdr)
	if st != http.StatusOK || plan["plan"] != planDigest {
		t.Fatalf("review POST /v1/downloads: got %d %v", st, plan)
	}

	// 3. Wrong plan digest returns 409 download_plan_changed.
	st, errBody := doParityRequest(t, http.MethodPost, ts.URL+"/v1/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": strings.Repeat("0", 64), "network": "full", "allow_large_download": false,
		},
		map[string]string{auth.APITokenHeader: testDesktopToken, "X-WGSE-Job-ID": "11111111-1111-4111-8111-111111111111"})
	if st != http.StatusConflict || errBody["error"].(map[string]any)["code"] != "download_plan_changed" {
		t.Fatalf("wrong plan: got %d %v, want 409 download_plan_changed", st, errBody)
	}

	// 4. Offline network mode refuses launch with 403 download_network_blocked.
	netMode = "off"
	st, errBody = doParityRequest(t, http.MethodPost, ts.URL+"/v1/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false,
		},
		map[string]string{auth.APITokenHeader: testDesktopToken, "X-WGSE-Job-ID": "22222222-2222-4222-8222-222222222222"})
	if st != http.StatusForbidden || errBody["error"].(map[string]any)["code"] != "download_network_blocked" {
		t.Fatalf("offline launch: got %d %v, want 403 download_network_blocked", st, errBody)
	}

	// 5. Online-only input is NEVER bypassed by download consent (409 file_online_only).
	netMode = "full"
	stub.downloadSub.OnlineOnlyFiles = []string{"cloud.vcf"}
	stub.downloadSub.OnlineOnlyKeys = []string{filepath.Join(allowedDir, "cloud.vcf")}
	st, errBody = doParityRequest(t, http.MethodPost, ts.URL+"/v1/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false,
		},
		map[string]string{auth.APITokenHeader: testDesktopToken, "X-WGSE-Job-ID": "33333333-3333-4333-8333-333333333333"})
	if st != http.StatusConflict || errBody["error"].(map[string]any)["code"] != "file_online_only" {
		t.Fatalf("online-only download launch: got %d %v, want 409 file_online_only", st, errBody)
	}
	stub.downloadSub.OnlineOnlyFiles = nil
	stub.downloadSub.OnlineOnlyKeys = nil

	// 6. Valid launch submits job with X-WGSE-Job-ID, X-WGSE-Origin, and approved_download_plan.
	jobID := "44444444-4444-4444-8444-444444444444"
	st, launched := doParityRequest(t, http.MethodPost, ts.URL+"/v1/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false,
		},
		map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Job-ID":     jobID,
			"X-WGSE-Origin":     url.PathEscape(`{"surface":"tools","people":["Alice"]}`),
		})
	if st != http.StatusAccepted || launched["id"] != jobID {
		t.Fatalf("valid launch: got %d %v", st, launched)
	}
	snap, err := mgr.Wait(context.Background(), jobID, 5*time.Second)
	if err != nil || snap.Status() != jobs.StatusSucceeded {
		t.Fatalf("Wait launched job: err=%v status=%v", err, snap)
	}
	if snap.Origin() == nil || snap.Origin().Surface != "tools" {
		t.Fatalf("expected origin surface=tools, got %+v", snap.Origin())
	}
	spawner.mu.Lock()
	if len(spawner.requests) != 1 || spawner.requests[0]["approved_download_plan"] != planDigest {
		t.Fatalf("expected worker to receive approved_download_plan=%s, got %+v", planDigest, spawner.requests)
	}
	spawner.mu.Unlock()
}

func TestNativeLibraryScanImportAndSuggestRoutesAndRemote403(t *testing.T) {
	root := t.TempDir()
	intake := filepath.Join(root, "intake")
	if err := os.MkdirAll(intake, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(intake, "alice.vcf")
	_ = os.WriteFile(vcfPath, []byte("##fileformat=VCFv4.2\n"), 0o644)

	stub := &stubParityPreflight{
		scanQuickRes: &jobs.LibraryScanQuickResult{
			Plan: map[string]any{
				"schema":      libraryPlanSchema,
				"scanned":     []string{intake},
				"layout":      "auto",
				"origin_mode": "auto",
				"depth":       "quick",
				"entries": []any{
					map[string]any{
						"key":       "k1",
						"kind":      "genome",
						"name":      "Alice",
						"sample_id": "ALICE",
						"folder":    intake,
						"include":   true,
						"files": []any{
							map[string]any{"id": 0, "path": vcfPath, "name": "alice.vcf", "role": "vcf", "origin": "lab", "include": true},
						},
					},
				},
				"singlets":     []any{},
				"fingerprints": map[string]any{"0": "fp-secret-0"},
			},
			Progress: map[string]any{"dirs": 1, "files": 1, "matched": 1},
		},
		importRes: map[string]any{"imported": 1},
	}

	_, ts, remoteSpec, _, lib := startParityTestServer(t, stub, &recordingWorkerSpawner{}, []string{root}, root, nil, false, false)
	remoteURL, remoteCookie, _ := strings.Cut(remoteSpec, "|")
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	remoteHdr := map[string]string{"Cookie": remoteCookie}

	// 1. Remote sessions MUST be refused with 403 across all scan/import/suggest endpoints.
	for _, tc := range []struct {
		method string
		path   string
		body   any
	}{
		{http.MethodPost, "/v1/library/scan", map[string]any{"path": intake}},
		{http.MethodGet, "/v1/library/scan/" + strings.Repeat("d", 32), nil},
		{http.MethodDelete, "/v1/library/scan/" + strings.Repeat("d", 32), nil},
		{http.MethodPost, "/v1/library/import", map[string]any{"version": strings.Repeat("a", 64), "scan_id": strings.Repeat("d", 32), "decisions": []any{}}},
		{http.MethodPost, "/v1/library/suggest", map[string]any{"root": "r", "path": "a.vcf", "id": "11111111-1111-4111-8111-111111111111"}},
		{http.MethodDelete, "/v1/library/suggest?id=11111111-1111-4111-8111-111111111111", nil},
	} {
		st, _ := doParityRequest(t, tc.method, remoteURL+tc.path, tc.body, remoteHdr)
		if st != http.StatusForbidden {
			t.Fatalf("remote %s %s: got %d, want 403", tc.method, tc.path, st)
		}
	}

	// 2. Quick scan returns 200 with scan_id and strips internal fingerprints.
	st, quick := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": intake}, desktopHdr)
	if st != http.StatusOK {
		t.Fatalf("quick scan: got %d %v", st, quick)
	}
	scanID, _ := quick["scan_id"].(string)
	if !libraryScanIDRe.MatchString(scanID) {
		t.Fatalf("expected 32-hex scan_id, got %q", scanID)
	}
	if _, leaked := quick["fingerprints"]; leaked {
		t.Fatalf("quick scan response leaked internal fingerprints: %v", quick)
	}

	// 3. Stale library version on import returns 409 library_changed.
	st, stale := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/import", map[string]any{
		"version":   strings.Repeat("0", 64),
		"scan_id":   scanID,
		"decisions": []any{},
	}, desktopHdr)
	if st != http.StatusConflict || stale["error"].(map[string]any)["code"] != "library_changed" {
		t.Fatalf("stale version import: got %d %v, want 409 library_changed", st, stale)
	}

	// 4. Valid import forwards retained fingerprint to evaluator and releases scan_id.
	snap, err := lib.Snapshot(context.Background(), library.SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	st, imported := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/import", map[string]any{
		"version": snap.Version,
		"scan_id": scanID,
		"decisions": []any{
			map[string]any{"key": "k1", "name": "Alice", "lab": []int{0}},
		},
	}, desktopHdr)
	if st != http.StatusOK || imported["imported"] != float64(1) {
		t.Fatalf("valid import: got %d %v", st, imported)
	}
	stub.mu.Lock()
	if len(stub.importCalls) != 1 || !stub.importCalls[0].Retained {
		t.Fatalf("expected 1 retained import call, got %+v", stub.importCalls)
	}
	entries := stub.importCalls[0].Plan["entries"].([]any)
	files := entries[0].(map[string]any)["files"].([]any)
	if files[0].(map[string]any)["fingerprint"] != "fp-secret-0" {
		t.Fatalf("expected retained fingerprint forwarded, got %+v", files[0])
	}
	stub.mu.Unlock()

	// Re-importing the already-released scan_id returns 404.
	st, _ = doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/import", map[string]any{
		"version": imported["version"], "scan_id": scanID, "decisions": []any{},
	}, desktopHdr)
	if st != http.StatusNotFound {
		t.Fatalf("re-import released scan_id: got %d, want 404", st)
	}

	// 5. Deep scan returns 202, status reaches done, DELETE cancels/discards.
	st, deep := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": intake, "depth": "deep"}, desktopHdr)
	if st != http.StatusAccepted {
		t.Fatalf("deep scan: got %d %v", st, deep)
	}
	deepID := deep["scan_id"].(string)
	deadline := time.Now().Add(3 * time.Second)
	var statusView map[string]any
	for time.Now().Before(deadline) {
		st, statusView = doParityRequest(t, http.MethodGet, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr)
		if st == http.StatusOK && statusView["state"] == "done" {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if statusView["state"] != "done" || statusView["plan"] == nil {
		t.Fatalf("deep scan did not finish: %v", statusView)
	}
	st, cancelled := doParityRequest(t, http.MethodDelete, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr)
	if st != http.StatusOK || cancelled["state"] != "cancelled" {
		t.Fatalf("cancel deep scan: got %d %v", st, cancelled)
	}

	// 6. DELETE /v1/library/suggest?id=<uuid> succeeds and rejects invalid UUIDs.
	st, cancelSug := doParityRequest(t, http.MethodDelete, ts.URL+"/v1/library/suggest?id=11111111-1111-4111-8111-111111111111", nil, desktopHdr)
	if st != http.StatusOK || cancelSug["ok"] != true {
		t.Fatalf("DELETE /v1/library/suggest: got %d %v", st, cancelSug)
	}
	st, _ = doParityRequest(t, http.MethodDelete, ts.URL+"/v1/library/suggest?id=not-a-uuid", nil, desktopHdr)
	if st != http.StatusBadRequest {
		t.Fatalf("invalid DELETE /v1/library/suggest: got %d, want 400", st)
	}
}

func TestNativeGuardedConversionRemovalAndLabFileProtected(t *testing.T) {
	root := t.TempDir()
	personDir := filepath.Join(root, "Dave")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	labBAM := filepath.Join(personDir, "lab.bam")
	genBAM := filepath.Join(personDir, "gen.bam")
	_ = os.WriteFile(labBAM, []byte("bam-lab"), 0o644)
	_ = os.WriteFile(genBAM, []byte("bam-gen"), 0o644)
	catalog := `schema = "wgsextract.mygenomes.genome/1"
id = "dave-1"
name = "Dave"

[[files]]
path = "lab.bam"
role = "alignment"
origin = "lab"

[[files]]
path = "gen.bam"
role = "alignment"
origin = "generated"
`
	_ = os.WriteFile(filepath.Join(personDir, "genome-config.toml"), []byte(catalog), 0o644)

	spawner := &recordingWorkerSpawner{
		handler: func(req map[string]any) map[string]any {
			switch req["op"] {
			case "bam/to-cram":
				params := req["params"].(map[string]any)
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"conversion": map[string]any{
							"source": []any{map[string]any{"path": params["input"]}},
							"outputs": []any{
								map[string]any{"path": filepath.Join(personDir, "out.cram")},
							},
						},
					},
				}
			case "bam/verify-conversion":
				ev := req["conversion_evidence"].(map[string]any)
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"verification": map[string]any{
							"source":    ev["source"],
							"outputs":   ev["outputs"],
							"status":    "equivalent",
							"removable": true,
						},
					},
				}
			default:
				return map[string]any{"status": "ok"}
			}
		},
	}

	stub := &stubParityPreflight{}
	_, ts, remoteSpec, mgr, _ := startParityTestServer(t, stub, spawner, []string{root}, root, nil, true, true)
	remoteURL, remoteCookie, _ := strings.Cut(remoteSpec, "|")
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Remote sessions MUST get 403 on all 3 guarded ops.
	for _, op := range []string{"ref/library-delete", "bam/verify-conversion", "bam/remove-source"} {
		st, _ := doParityRequest(t, http.MethodPost, remoteURL+"/v1/ops/"+op, map[string]any{}, map[string]string{"Cookie": remoteCookie})
		if st != http.StatusForbidden {
			t.Fatalf("remote POST /v1/ops/%s: got %d, want 403", op, st)
		}
	}

	// 2. ref/library-delete executes cleanly when destructive is enabled.
	st, refDel := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/ref/library-delete?wait=5",
		map[string]any{"genome": "hs38", "expected": "tok123"}, desktopHdr)
	if st != http.StatusOK || refDel["status"] != "succeeded" {
		t.Fatalf("ref/library-delete: got %d %v", st, refDel)
	}

	// 3. Convert -> verify -> remove on catalogued LAB original MUST fail with 403 lab_file_protected (#2652)!
	st, convLab := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/to-cram?wait=5",
		map[string]any{"input": labBAM, "outdir": personDir}, desktopHdr)
	if st != http.StatusOK || convLab["status"] != "succeeded" {
		t.Fatalf("lab bam/to-cram: got %d %v", st, convLab)
	}
	st, verLab := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/verify-conversion?wait=5",
		map[string]any{"conversion_job_id": convLab["id"]}, desktopHdr)
	if st != http.StatusOK || verLab["status"] != "succeeded" {
		t.Fatalf("lab bam/verify-conversion: got %d %v", st, verLab)
	}
	st, refusedLab := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/remove-source",
		map[string]any{"verification_job_id": verLab["id"], "confirmed": true}, desktopHdr)
	if st != http.StatusForbidden || refusedLab["error"].(map[string]any)["code"] != "lab_file_protected" {
		t.Fatalf("lab bam/remove-source: got %d %v, want 403 lab_file_protected", st, refusedLab)
	}

	// 4. Convert -> verify -> remove on catalogued GENERATED file succeeds and passes conversion_evidence!
	st, convGen := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/to-cram?wait=5",
		map[string]any{"input": genBAM, "outdir": personDir}, desktopHdr)
	if st != http.StatusOK || convGen["status"] != "succeeded" {
		t.Fatalf("gen bam/to-cram: got %d %v", st, convGen)
	}
	st, verGen := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/verify-conversion?wait=5",
		map[string]any{"conversion_job_id": convGen["id"]}, desktopHdr)
	if st != http.StatusOK || verGen["status"] != "succeeded" {
		t.Fatalf("gen bam/verify-conversion: got %d %v", st, verGen)
	}
	st, removedGen := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/remove-source?wait=5",
		map[string]any{"verification_job_id": verGen["id"], "confirmed": true}, desktopHdr)
	if st != http.StatusOK || removedGen["status"] != "succeeded" {
		t.Fatalf("gen bam/remove-source: got %d %v", st, removedGen)
	}
	_ = mgr
	spawner.mu.Lock()
	lastReq := spawner.requests[len(spawner.requests)-1]
	spawner.mu.Unlock()
	if lastReq["op"] != "bam/remove-source" || lastReq["conversion_evidence"] == nil {
		t.Fatalf("expected bam/remove-source worker to receive conversion_evidence, got %+v", lastReq)
	}
}
