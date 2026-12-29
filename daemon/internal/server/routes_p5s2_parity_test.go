package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime/pprof"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

type stubParityPreflight struct {
	mu                 sync.Mutex
	downloadCalls      []map[string]any
	downloadErr        error
	downloadReviewPlan *jobs.DownloadRerun
	downloadSub        *jobs.PreparedSubmission

	scanQuickCalls  []jobs.LibraryScanRequest
	scanQuickRes    *jobs.LibraryScanQuickResult
	scanValidateErr error
	importCalls     []jobs.LibraryImportRequest
	importRes       []jobs.LibraryImportItem
	importErr       error
	importFn        func(ctx context.Context, req jobs.LibraryImportRequest) ([]jobs.LibraryImportItem, error)

	prepareFn func(req jobs.PrepareRequest) (*jobs.PreparedSubmission, error)
}

func (s *stubParityPreflight) ListOperations(_ context.Context, _ jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return nil, nil
}

func (s *stubParityPreflight) DescribeOperation(_ context.Context, opName string, _ jobs.PreflightContext) (*jobs.OperationDescription, error) {
	return &jobs.OperationDescription{Op: opName, Kind: jobs.KindJob, Certification: "Tested", Params: map[string]any{}}, nil
}

func (s *stubParityPreflight) Estimate(_ context.Context, _ jobs.EstimateRequest) (*jobs.Estimate, error) {
	return readyEstimate(map[string]any{}), nil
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

func (s *stubParityPreflight) PreparePublicDownload(_ context.Context, body map[string]any, _ string, _ jobs.PreflightContext) (*jobs.PublicDownloadResult, error) {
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
	if plan != nil && plan.Plan != "" && body["plan"] != plan.Plan {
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

func (s *stubParityPreflight) LibraryImport(ctx context.Context, req jobs.LibraryImportRequest) ([]jobs.LibraryImportItem, error) {
	s.mu.Lock()
	s.importCalls = append(s.importCalls, req)
	res := s.importRes
	err := s.importErr
	fn := s.importFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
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

func (w *fakeJSONWorker) PID() int              { return 4242 }
func (w *fakeJSONWorker) Stdin() io.WriteCloser { return w.stdin }
func (w *fakeJSONWorker) Stdout() io.ReadCloser { return w.stdout }
func (w *fakeJSONWorker) Wait() (int, string, error) {
	<-w.done
	return 0, "", nil
}
func (w *fakeJSONWorker) Terminate(_ context.Context, _ time.Duration) error { return nil }

type recordingWorkerSpawner struct {
	mu          sync.Mutex
	requests    []map[string]any
	rawRequests []string
	handler     func(req map[string]any) map[string]any
}

func (sp *recordingWorkerSpawner) Spawn(_ context.Context, _ jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer outW.Close()
		defer inR.Close()
		rawBytes, err := bufio.NewReader(inR).ReadBytes('\n')
		if err != nil && len(rawBytes) == 0 {
			return
		}
		dec := json.NewDecoder(bytes.NewReader(rawBytes))
		dec.UseNumber()
		var req map[string]any
		if err := dec.Decode(&req); err != nil {
			return
		}
		sp.mu.Lock()
		sp.requests = append(sp.requests, req)
		sp.rawRequests = append(sp.rawRequests, string(rawBytes))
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
	stateDir := realServerTempDir(t)
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:           filepath.Join(stateDir, "jobs"),
		Allowed:           allowed,
		Spawner:           spawner,
		DesktopDataDir:    filepath.Join(stateDir, "desktop"),
		ServerActivityDir: filepath.Join(stateDir, "activity"),
	}))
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
	checkWorkspaceDrainedAtCleanup(t, srv)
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
	started := time.Now()
	status, result, err := parityRequest(method, targetURL, body, headers)
	if err != nil {
		if os.IsTimeout(err) {
			_ = pprof.Lookup("goroutine").WriteTo(os.Stderr, 2)
		}
		t.Fatalf("request failed after %s: %v", time.Since(started), err)
	}
	return status, result
}

func parityRequest(method, targetURL string, body any, headers map[string]string) (int, map[string]any, error) {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return 0, nil, err
		}
		reader = strings.NewReader(string(raw))
	}
	req, err := http.NewRequest(method, targetURL, reader)
	if err != nil {
		return 0, nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	var parsed map[string]any
	err = json.NewDecoder(resp.Body).Decode(&parsed)
	return resp.StatusCode, parsed, err
}

func TestNativePublicDownloadsReviewLaunchOfflineAndRemote403(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	planDigest := strings.Repeat("a", 64)
	spawner := &recordingWorkerSpawner{}
	netMode := "full"

	stub := &stubParityPreflight{
		downloadReviewPlan: &jobs.DownloadRerun{
			Kind:    "public-download",
			Plan:    planDigest,
			Origins: []string{"https://example.org"},
			Files:   []string{"hs38.fa.gz"},
			Folders: []string{allowedDir},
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

	srv, ts, remoteSpec, mgr, _ := startParityTestServer(t, stub, spawner, []string{allowedDir}, "", &netMode, false, false)
	remoteURL, remoteCookie, _ := strings.Cut(remoteSpec, "|")
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Remote session MUST be refused with 403 bad_host.
	st, body := doParityRequest(t, http.MethodPost, remoteURL+"/v1/data/downloads",
		map[string]any{"kind": "reference", "id": "hs38"},
		map[string]string{"Cookie": remoteCookie})
	if st != http.StatusForbidden {
		t.Fatalf("remote POST /v1/data/downloads: got %d %v, want 403", st, body)
	}

	// 2. Desktop review returns 200 with plan AND single-use approval ticket.
	st, plan := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir}},
		desktopHdr)
	if st != http.StatusOK || plan["plan"] != planDigest {
		t.Fatalf("review POST /v1/data/downloads: got %d %v", st, plan)
	}
	ticket1, _ := plan["approval"].(string)
	if ticket1 == "" {
		t.Fatalf("desktop review must issue single-use approval ticket, got %v", plan)
	}

	// 3. Wrong plan digest returns 409 download_plan_changed.
	st, errBody := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": strings.Repeat("0", 64), "network": "full", "allow_large_download": false, "approval": ticket1,
		},
		map[string]string{auth.APITokenHeader: testDesktopToken, "X-WGSE-Job-ID": "11111111-1111-4111-8111-111111111111"})
	if st != http.StatusConflict || errBody["error"].(map[string]any)["code"] != "download_plan_changed" {
		t.Fatalf("wrong plan: got %d %v, want 409 download_plan_changed", st, errBody)
	}

	// 4. Offline network mode refuses launch with 403 download_network_blocked.
	netMode = "off"
	st, errBody = doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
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
	st, planOnline := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir}},
		desktopHdr)
	if st != http.StatusOK {
		t.Fatalf("review before online-only launch: got %d %v", st, planOnline)
	}
	ticketOnline, _ := planOnline["approval"].(string)
	stub.downloadSub.OnlineOnlyFiles = []string{"cloud.vcf"}
	stub.downloadSub.OnlineOnlyKeys = []string{filepath.Join(allowedDir, "cloud.vcf")}
	st, errBody = doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false, "approval": ticketOnline,
		},
		map[string]string{auth.APITokenHeader: testDesktopToken, "X-WGSE-Job-ID": "33333333-3333-4333-8333-333333333333"})
	if st != http.StatusConflict || errBody["error"].(map[string]any)["code"] != "file_online_only" {
		t.Fatalf("online-only download launch: got %d %v, want 409 file_online_only", st, errBody)
	}
	stub.downloadSub.OnlineOnlyFiles = nil
	stub.downloadSub.OnlineOnlyKeys = nil

	// 6. Valid desktop launch with fresh approval submits job with X-WGSE-Job-ID, X-WGSE-Origin, and approved_download_plan.
	st, planValid := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir}},
		desktopHdr)
	if st != http.StatusOK {
		t.Fatalf("review before valid launch: got %d %v", st, planValid)
	}
	ticketValid, _ := planValid["approval"].(string)
	jobID := "44444444-4444-4444-8444-444444444444"
	st, launched := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false, "approval": ticketValid,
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

	// 7. P0 #1: Replaying the unchanged plan digest with a NEW UUID (no fresh approval) MUST fail (409).
	st, replayNoTicket := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false,
		},
		map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Job-ID":     "55555555-5555-4555-8555-555555555555",
		})
	if st != http.StatusConflict || replayNoTicket["error"].(map[string]any)["code"] != "download_plan_changed" {
		t.Fatalf("replay with new UUID without approval: got %d %v, want 409 download_plan_changed", st, replayNoTicket)
	}

	// 8. P0 #1: Replaying the ALREADY-CONSUMED approval ticket with a NEW UUID MUST fail (409).
	st, replayUsed := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{
			"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
			"plan": planDigest, "network": "full", "allow_large_download": false, "approval": ticketValid,
		},
		map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Job-ID":     "66666666-6666-4666-8666-666666666666",
		})
	if st != http.StatusConflict || replayUsed["error"].(map[string]any)["code"] != "download_plan_changed" {
		t.Fatalf("replay of consumed approval ticket: got %d %v, want 409 download_plan_changed", st, replayUsed)
	}

	// 9. P0 #1: Switching network mode to Off WHILE waiting for admissionGate MUST block launch (403).
	st, planWait := doParityRequest(t, http.MethodPost, ts.URL+"/v1/data/downloads",
		map[string]any{"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir}},
		desktopHdr)
	if st != http.StatusOK {
		t.Fatalf("review before waiting launch: got %d %v", st, planWait)
	}
	ticketWait, _ := planWait["approval"].(string)

	var netMu sync.Mutex
	srv.cfg.EffectiveNetworkMode = func() string {
		netMu.Lock()
		defer netMu.Unlock()
		return netMode
	}

	ws := acquireTestWorkspace(t, srv).mustSnapshot()
	ws.admissionGate <- struct{}{}
	type launchOutcome struct {
		status int
		body   map[string]any
		err    error
	}
	resCh := make(chan launchOutcome, 1)
	go func() {
		cst, cbody, requestErr := parityRequest(http.MethodPost, ts.URL+"/v1/data/downloads",
			map[string]any{
				"kind": "analysis", "id": "health/pgs", "options": map[string]any{"outdir": allowedDir},
				"plan": planDigest, "network": "full", "allow_large_download": false, "approval": ticketWait,
			},
			map[string]string{
				auth.APITokenHeader: testDesktopToken,
				"X-WGSE-Job-ID":     "77777777-7777-4777-8777-777777777777",
			})
		resCh <- launchOutcome{status: cst, body: cbody, err: requestErr}
	}()
	time.Sleep(40 * time.Millisecond)
	netMu.Lock()
	netMode = "off"
	netMu.Unlock()
	<-ws.admissionGate

	var out launchOutcome
	select {
	case out = <-resCh:
	case <-time.After(6 * time.Second):
		t.Fatal("download request did not finish")
	}
	if out.err != nil {
		t.Fatal(out.err)
	}
	if out.status != http.StatusForbidden || out.body["error"].(map[string]any)["code"] != "download_network_blocked" {
		t.Fatalf("switch to Off while waiting on admissionGate: got %d %v, want 403 download_network_blocked", out.status, out.body)
	}
	spawner.mu.Lock()
	if len(spawner.requests) != 1 {
		t.Fatalf("expected no extra job admitted after Off switch, got %d requests", len(spawner.requests))
	}
	spawner.mu.Unlock()
}

func TestCLIOnlyDownloadsPreservesWireContractAndBlocksOffWhileWaiting(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	planDigest := strings.Repeat("b", 64)
	var netMu sync.Mutex
	netMode := "full"

	spawner := &recordingWorkerSpawner{}
	stub := &stubParityPreflight{
		downloadReviewPlan: &jobs.DownloadRerun{
			Kind:    "public-download",
			Plan:    planDigest,
			Origins: []string{"https://example.org"},
			Files:   []string{"hs38.fa.gz"},
			Folders: []string{allowedDir},
		},
		downloadSub: &jobs.PreparedSubmission{
			Op:                   "ref/get",
			Kind:                 jobs.KindJob,
			Params:               map[string]any{"outdir": allowedDir, "network": "full"},
			Outdir:               allowedDir,
			WriteFolders:         []string{allowedDir},
			ApprovedDownloadPlan: &planDigest,
		},
	}

	stateDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:           filepath.Join(stateDir, "jobs"),
		Allowed:           []string{allowedDir},
		Spawner:           spawner,
		DesktopDataDir:    filepath.Join(stateDir, "desktop"),
		ServerActivityDir: filepath.Join(stateDir, "activity"),
	}))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = mgr.Close(ctx)
	})

	cliToken := strings.Repeat("c", 48)
	srv, err := New(Config{
		APIToken:           cliToken,
		CLIOnly:            true,
		NativeJobManager:   mgr,
		PreflightEvaluator: stub,
		PreflightAllowed:   []string{allowedDir},
		EffectiveNetworkMode: func() string {
			netMu.Lock()
			defer netMu.Unlock()
			return netMode
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)

	cliHdr := map[string]string{"Authorization": "Bearer " + cliToken}
	st, review := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ref/downloads",
		map[string]any{"kind": "reference", "id": "hs38"}, cliHdr)
	if st != http.StatusOK || review["plan"] != planDigest {
		t.Fatalf("CLI review: got %d %v", st, review)
	}
	if _, hasApproval := review["approval"]; hasApproval {
		t.Fatalf("CLI review must preserve CLI wire contract without desktop approval field: %v", review)
	}

	jobID := "88888888-8888-4888-8888-888888888888"
	st, launched := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ref/downloads",
		map[string]any{
			"kind": "reference", "id": "hs38",
			"plan": planDigest, "network": "full", "allow_large_download": false,
		},
		map[string]string{"Authorization": "Bearer " + cliToken, "X-WGSE-Job-ID": jobID})
	if st != http.StatusAccepted || launched["id"] != jobID {
		t.Fatalf("CLI launch: got %d %v", st, launched)
	}

	ws := acquireTestWorkspace(t, srv).mustSnapshot()
	ws.admissionGate <- struct{}{}
	resCh := make(chan int, 1)
	go func() {
		cst, _ := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ref/downloads",
			map[string]any{
				"kind": "reference", "id": "hs38",
				"plan": planDigest, "network": "full", "allow_large_download": false,
			},
			map[string]string{"Authorization": "Bearer " + cliToken, "X-WGSE-Job-ID": "99999999-9999-4999-8999-999999999999"})
		resCh <- cst
	}()
	time.Sleep(40 * time.Millisecond)
	netMu.Lock()
	netMode = "off"
	netMu.Unlock()
	<-ws.admissionGate
	if got := <-resCh; got != http.StatusForbidden {
		t.Fatalf("CLI switch to Off while waiting: got %d, want 403", got)
	}
}

// libraryScanPlan decodes a helper plan the way the preflight bridge does.
func libraryScanPlan(t *testing.T, plan map[string]any) *jobs.LibraryScanPlan {
	t.Helper()
	raw, err := json.Marshal(plan)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := jobs.DecodeLibraryScanPlan(raw)
	if err != nil {
		t.Fatal(err)
	}
	return decoded
}

func TestNativeLibraryScanImportAndSuggestRoutesAndRemote403(t *testing.T) {
	t.Parallel()
	root := realServerTempDir(t)
	intake := filepath.Join(root, "intake")
	if err := os.MkdirAll(intake, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(intake, "alice.vcf")
	_ = os.WriteFile(vcfPath, []byte("##fileformat=VCFv4.2\n"), 0o644)

	stub := &stubParityPreflight{
		scanQuickRes: &jobs.LibraryScanQuickResult{
			Plan: libraryScanPlan(t, map[string]any{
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
						"lab_count": 1, "generated_count": 0,
						"files": []any{
							map[string]any{"id": 0, "path": vcfPath, "name": "alice.vcf", "role": "vcf", "origin": "lab", "include": true, "size": 21, "folder": ""},
						},
					},
				},
				"singlets":     []any{},
				"fingerprints": map[string]any{"0": "fp-secret-0"},
			}),
			Progress: jobs.LibraryScanProgress{Folders: 1, Entries: 1, Files: 1},
		},
		importRes: []jobs.LibraryImportItem{{ID: "p1", Name: "Alice", Created: true, Added: []string{vcfPath}}},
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
	quickStarted := time.Now()
	st, quick := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": intake}, desktopHdr)
	t.Logf("quick-scan request latency: %s", time.Since(quickStarted))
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
	// The stale attempt must leave the original reviewed scan usable.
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
	if items, _ := imported["imported"].([]any); st != http.StatusOK || len(items) != 1 {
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
	if initProg, ok := deep["progress"].(map[string]any); !ok {
		t.Fatalf("deep scan missing progress map: %v", deep)
	} else {
		for _, wantKey := range []string{"folders", "entries", "files"} {
			if _, has := initProg[wantKey]; !has {
				t.Fatalf("initial deep scan progress missing %q: %v", wantKey, initProg)
			}
		}
		if _, hasDirs := initProg["dirs"]; hasDirs {
			t.Fatalf("initial deep scan progress must not use legacy 'dirs' key: %v", initProg)
		}
	}
	deepID := deep["scan_id"].(string)
	deadline := time.Now().Add(3 * time.Second)
	var statusView map[string]any
	for time.Now().Before(deadline) {
		st, statusView = doParityRequest(t, http.MethodGet, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr)
		if st == http.StatusOK && statusView["state"] == "done" {
			break
		}
		time.Sleep(2 * time.Millisecond)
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
	t.Parallel()
	root := realServerTempDir(t)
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
			case "reads/convert":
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
	for _, op := range []string{"ref/remove", "bam/verify-conversion", "bam/remove-source"} {
		st, _ := doParityRequest(t, http.MethodPost, remoteURL+"/v1/ops/"+op, map[string]any{}, map[string]string{"Cookie": remoteCookie})
		if st != http.StatusForbidden {
			t.Fatalf("remote POST /v1/ops/%s: got %d, want 403", op, st)
		}
	}

	// 2. ref/remove executes cleanly when destructive is enabled.
	st, refDel := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/ref/remove?wait=5",
		map[string]any{"genome": "hs38", "expected": "tok123"}, desktopHdr)
	if st != http.StatusOK || refDel["status"] != "succeeded" {
		t.Fatalf("ref/remove: got %d %v", st, refDel)
	}

	// 3. Convert -> verify -> remove on catalogued LAB original MUST fail with 403 lab_file_protected (#2652)!
	st, convLab := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/reads/convert?wait=5",
		map[string]any{"to": "cram", "input": labBAM, "outdir": personDir}, desktopHdr)
	if st != http.StatusOK || convLab["status"] != "succeeded" {
		t.Fatalf("lab reads/convert: got %d %v", st, convLab)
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
	st, convGen := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/reads/convert?wait=5",
		map[string]any{"to": "cram", "input": genBAM, "outdir": personDir}, desktopHdr)
	if st != http.StatusOK || convGen["status"] != "succeeded" {
		t.Fatalf("gen reads/convert: got %d %v", st, convGen)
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

func startVerifiedSourceRemoval(t *testing.T) (*Server, *httptest.Server, *jobs.Manager, string) {
	t.Helper()
	root := realServerTempDir(t)
	genBAM := filepath.Join(root, "gen.bam")
	_ = os.WriteFile(genBAM, []byte("bam-gen"), 0o644)

	spawner := &recordingWorkerSpawner{
		handler: func(req map[string]any) map[string]any {
			switch req["op"] {
			case "reads/convert":
				params := req["params"].(map[string]any)
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"conversion": map[string]any{
							"source":  []any{map[string]any{"path": params["input"]}},
							"outputs": []any{map[string]any{"path": filepath.Join(root, "out.cram")}},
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
	srv, ts, _, mgr, _ := startParityTestServer(t, stub, spawner, []string{root}, root, nil, true, true)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	st, conv := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/reads/convert?wait=5",
		map[string]any{"to": "cram", "input": genBAM, "outdir": root}, desktopHdr)
	if st != http.StatusOK || conv["status"] != "succeeded" {
		t.Fatalf("reads/convert: got %d %v", st, conv)
	}
	st, ver := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/verify-conversion?wait=5",
		map[string]any{"conversion_job_id": conv["id"]}, desktopHdr)
	if st != http.StatusOK || ver["status"] != "succeeded" {
		t.Fatalf("bam/verify-conversion: got %d %v", st, ver)
	}

	return srv, ts, mgr, ver["id"].(string)
}

func TestBamRemoveSourceFailsClosedWithoutLibraryService(t *testing.T) {
	t.Parallel()
	srv, ts, mgr, verificationID := startVerifiedSourceRemoval(t)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Direct mgr.Submit without CheckRemoveSource MUST fail closed.
	_, directErr := mgr.Submit(jobs.SubmitRequest{
		Op:     jobs.RemoveSourceOp,
		Kind:   jobs.KindJob,
		Params: map[string]any{"verification_job_id": verificationID, "confirmed": true},
	})
	if directErr == nil {
		t.Fatalf("expected mgr.Submit(RemoveSourceOp) without CheckRemoveSource to fail closed")
	}

	// 2. With jobs still attached but no library, the HTTP route MUST refuse (503).
	lib := srv.currentNativeLibrary()
	t.Cleanup(func() { _ = lib.Close() })
	srv.UpdateNativeLibrary(nil)
	st, errBody := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/remove-source",
		map[string]any{"verification_job_id": verificationID, "confirmed": true}, desktopHdr)
	if st != http.StatusServiceUnavailable || errBody["error"].(map[string]any)["code"] != "library_unavailable" {
		t.Fatalf("bam/remove-source without nativeLibrary: got %d %v, want 503 library_unavailable", st, errBody)
	}
}

func TestConversionReceiptPreservesNonRepresentableNanosecondInt64(t *testing.T) {
	t.Parallel()
	root := realServerTempDir(t)
	personDir := filepath.Join(root, "Eve")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	genBAM := filepath.Join(personDir, "gen.bam")
	_ = os.WriteFile(genBAM, []byte("bam-gen"), 0o644)
	catalog := `schema = "wgsextract.mygenomes.genome/1"
id = "eve-1"
name = "Eve"

[[files]]
path = "gen.bam"
role = "alignment"
origin = "generated"
`
	_ = os.WriteFile(filepath.Join(personDir, "genome-config.toml"), []byte(catalog), 0o644)

	const (
		exactMtimeNS = "1776123456789123457"
		exactCtimeNS = "1776123456789123459"
		exactIno     = "9007199254740993"
	)

	spawner := &recordingWorkerSpawner{
		handler: func(req map[string]any) map[string]any {
			switch req["op"] {
			case "reads/convert":
				params := req["params"].(map[string]any)
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"conversion": map[string]any{
							"source": []any{map[string]any{
								"path":     params["input"],
								"mtime_ns": json.Number(exactMtimeNS),
								"ctime_ns": json.Number(exactCtimeNS),
								"ino":      json.Number(exactIno),
							}},
							"outputs": []any{map[string]any{
								"path":     filepath.Join(personDir, "out.cram"),
								"mtime_ns": json.Number(exactMtimeNS),
							}},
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
	_, ts, _, _, _ := startParityTestServer(t, stub, spawner, []string{root}, root, nil, true, true)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	st, conv := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/reads/convert?wait=5",
		map[string]any{"to": "cram", "input": genBAM, "outdir": personDir}, desktopHdr)
	if st != http.StatusOK || conv["status"] != "succeeded" {
		t.Fatalf("reads/convert: got %d %v", st, conv)
	}
	st, ver := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/verify-conversion?wait=5",
		map[string]any{"conversion_job_id": conv["id"]}, desktopHdr)
	if st != http.StatusOK || ver["status"] != "succeeded" {
		t.Fatalf("bam/verify-conversion: got %d %v", st, ver)
	}
	st, rem := doParityRequest(t, http.MethodPost, ts.URL+"/v1/ops/bam/remove-source?wait=5",
		map[string]any{"verification_job_id": ver["id"], "confirmed": true}, desktopHdr)
	if st != http.StatusOK || rem["status"] != "succeeded" {
		t.Fatalf("bam/remove-source: got %d %v", st, rem)
	}

	spawner.mu.Lock()
	defer spawner.mu.Unlock()
	if len(spawner.rawRequests) != 3 {
		t.Fatalf("expected 3 worker invocations, got %d", len(spawner.rawRequests))
	}
	for idx, label := range map[int]string{1: "verify-conversion", 2: "remove-source"} {
		raw := spawner.rawRequests[idx]
		for _, want := range []string{exactMtimeNS, exactCtimeNS, exactIno} {
			if !strings.Contains(raw, want) {
				t.Fatalf("%s worker payload lost int64 precision for %s: %s", label, want, raw)
			}
		}
	}
}

func TestLibraryImportSerializedWithRootRevocationAndMutations(t *testing.T) {
	t.Parallel()
	root := realServerTempDir(t)
	intake := filepath.Join(root, "intake")
	if err := os.MkdirAll(intake, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(intake, "s.vcf")
	_ = os.WriteFile(vcfPath, []byte("##fileformat=VCFv4.2\n"), 0o644)

	entered := make(chan struct{})
	release := make(chan struct{})
	stub := &stubParityPreflight{
		importFn: func(_ context.Context, _ jobs.LibraryImportRequest) ([]jobs.LibraryImportItem, error) {
			close(entered)
			<-release
			return []jobs.LibraryImportItem{}, nil
		},
	}

	_, ts, _, _, lib := startParityTestServer(t, stub, &recordingWorkerSpawner{}, []string{root}, root, nil, false, false)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}
	snap, err := lib.Snapshot(context.Background(), library.SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}

	importDone := make(chan int, 1)
	go func() {
		st, _ := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/import", map[string]any{
			"version": snap.Version,
			"plan": map[string]any{
				"schema":   libraryPlanSchema,
				"entries":  []any{},
				"singlets": []any{},
			},
		}, desktopHdr)
		importDone <- st
	}()

	<-entered

	revokeDone := make(chan struct{})
	go func() {
		lib.SetAllowedRoots(nil)
		close(revokeDone)
	}()

	select {
	case <-revokeDone:
		t.Fatal("SetAllowedRoots completed while library import was still in flight")
	case <-time.After(60 * time.Millisecond):
	}

	close(release)
	if st := <-importDone; st != http.StatusOK {
		t.Fatalf("library import status = %d, want 200", st)
	}
	select {
	case <-revokeDone:
	case <-time.After(2 * time.Second):
		t.Fatal("SetAllowedRoots did not unblock after library import completed")
	}
}

func TestCompletedScansRejectedAfterWorkspaceChange(t *testing.T) {
	t.Parallel()
	root := realServerTempDir(t)
	intake := filepath.Join(root, "intake")
	if err := os.MkdirAll(intake, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(intake, "alice.vcf")
	_ = os.WriteFile(vcfPath, []byte("##fileformat=VCFv4.2\n"), 0o644)

	stub := &stubParityPreflight{
		scanQuickRes: &jobs.LibraryScanQuickResult{
			Plan: libraryScanPlan(t, map[string]any{
				"schema":       libraryPlanSchema,
				"scanned":      []string{intake},
				"layout":       "auto",
				"origin_mode":  "auto",
				"depth":        "quick",
				"entries":      []any{},
				"singlets":     []any{},
				"fingerprints": map[string]any{},
			}),
			Progress: jobs.LibraryScanProgress{Folders: 1, Entries: 1, Files: 1},
		},
		importRes: []jobs.LibraryImportItem{},
	}

	srv, ts, _, _, _ := startParityTestServer(t, stub, &recordingWorkerSpawner{}, []string{root}, root, nil, false, false)
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	st, quick := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": intake}, desktopHdr)
	if st != http.StatusOK {
		t.Fatalf("quick scan: got %d %v", st, quick)
	}
	quickID, _ := quick["scan_id"].(string)

	st, deep := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/scan", map[string]any{"path": intake, "depth": "deep"}, desktopHdr)
	if st != http.StatusAccepted {
		t.Fatalf("deep scan: got %d %v", st, deep)
	}
	deepID, _ := deep["scan_id"].(string)
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		st, v := doParityRequest(t, http.MethodGet, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr)
		if st == http.StatusOK && v["state"] == "done" {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	newRoot := realServerTempDir(t)
	newLib := library.NewService(library.Options{
		AllowedRoots:  []string{newRoot},
		MyGenomesRoot: newRoot,
		RegistryPath:  filepath.Join(realServerTempDir(t), "library.json"),
	})
	srv.UpdateNativeLibrary(newLib)

	if st, body := doParityRequest(t, http.MethodGet, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr); st != http.StatusNotFound {
		t.Fatalf("old deep scan status after workspace change: got %d %v, want 404", st, body)
	}
	if st, body := doParityRequest(t, http.MethodDelete, ts.URL+"/v1/library/scan/"+deepID, nil, desktopHdr); st != http.StatusNotFound {
		t.Fatalf("old deep scan cancel after workspace change: got %d %v, want 404", st, body)
	}

	for _, oldID := range []string{quickID, deepID} {
		newSnap, err := newLib.Snapshot(context.Background(), library.SnapshotOptions{})
		if err != nil {
			t.Fatal(err)
		}
		st, body := doParityRequest(t, http.MethodPost, ts.URL+"/v1/library/import", map[string]any{
			"version":   newSnap.Version,
			"scan_id":   oldID,
			"decisions": []any{},
		}, desktopHdr)
		if st != http.StatusNotFound {
			t.Fatalf("old scan %s import after workspace change: got %d %v, want 404", oldID, st, body)
		}
	}
}

func TestDeepScanChunkedPlanAndReapsChildOnOversizedLine(t *testing.T) {
	py, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	modRoot := t.TempDir()
	pkgDir := filepath.Join(modRoot, "wgsextract_cli", "server")
	if err := os.MkdirAll(pkgDir, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(modRoot, "wgsextract_cli", "__init__.py"), []byte(""), 0o644)
	_ = os.WriteFile(filepath.Join(pkgDir, "__init__.py"), []byte(""), 0o644)
	script := `import json, sys
req = json.loads(sys.stdin.readline())
mode = req.get("path", "")
if mode == "oversized":
    sys.stdout.write('{"event":"done","blob":"' + ("x" * (17 * 1024 * 1024)) + '"}\n')
    sys.stdout.flush()
    sys.stdin.read()
elif mode in ("incomplete", "wrong-type", "missing-index", "null-index"):
    meta = {"schema":"s","scanned":[],"layout":"auto","origin_mode":"auto","depth":"deep"}
    proposal = {"key":"k1","kind":"genome","name":"Alice","sample_id":"A1","folder":"","include":True,"lab_count":1,"generated_count":0}
    section = 1 if mode == "wrong-type" else "entries"
    files = [{"id":0,"path":"/a/0.vcf"}] if mode == "incomplete" else []
    index = {} if mode == "missing-index" else {"index": None if mode == "null-index" else 0}
    for event in (
        {"event":"plan_meta","meta":meta},
        {"event":"plan_proposal","section":"entries","proposal":proposal},
        {"event":"plan_files","section":section,**index,"files":files,"fingerprints":{}},
        {"event":"done","progress":{"folders":2,"entries":5,"files":2}},
    ):
        sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()
else:
    sys.stdout.write(json.dumps({"event":"progress","progress":{"folders":2,"entries":5,"files":3}}) + "\n")
    sys.stdout.write(json.dumps({"event":"plan_meta","meta":{"schema":"wgsextract.mygenomes-plan/1","scanned":[mode],"layout":"auto","origin_mode":"auto","depth":"deep"}}) + "\n")
    sys.stdout.write(json.dumps({"event":"plan_proposal","section":"entries","proposal":{"key":"k1","kind":"genome","name":"Alice","sample_id":"A1","folder":mode,"include":True,"lab_count":2,"generated_count":0,"files":[]}}) + "\n")
    sys.stdout.write(json.dumps({"event":"plan_files","section":"entries","index":0,"files":[{"id":0,"path":"/a/0.vcf","name":"0.vcf","role":"vcf","origin":"lab","size":1,"folder":"","include":True}],"fingerprints":{"0":"fp0"}}) + "\n")
    sys.stdout.write(json.dumps({"event":"plan_files","section":"entries","index":0,"files":[{"id":1,"path":"/a/1.vcf","name":"1.vcf","role":"vcf","origin":"lab","size":1,"folder":"","include":True}],"fingerprints":{"1":"fp1"}}) + "\n")
    sys.stdout.write(json.dumps({"event":"done","progress":{"folders":2,"entries":5,"files":2}}) + "\n")
    sys.stdout.flush()
`
	if err := os.WriteFile(filepath.Join(pkgDir, "plan_helper.py"), []byte(script), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PYTHONPATH", modRoot)

	cancelCh := make(chan struct{})
	plan, prog, cancelled, errPayload := runDeepScanSubprocess(
		context.Background(), py, jobs.LibraryScanRequest{Path: "chunked"}, cancelCh, nil,
	)
	if cancelled || errPayload != nil || plan == nil {
		t.Fatalf("chunked deep scan failed: plan=%v prog=%v cancelled=%v err=%v", plan, prog, cancelled, errPayload)
	}
	if len(plan.Entries) != 1 {
		t.Fatalf("expected 1 entry, got %v", plan.Entries)
	}
	files, fps := plan.Entries[0].Files, plan.Fingerprints
	if len(files) != 2 || files[1].Path != "/a/1.vcf" || fps["0"] != "fp0" || fps["1"] != "fp1" {
		t.Fatalf("chunked files/fingerprints mismatch: files=%v fps=%v", files, fps)
	}
	if *prog != (jobs.LibraryScanProgress{Folders: 2, Entries: 5, Files: 2}) {
		t.Fatalf("unexpected progress: %v", *prog)
	}

	for _, mode := range []string{"incomplete", "wrong-type", "missing-index", "null-index"} {
		plan, _, cancelled, errPayload := runDeepScanSubprocess(
			context.Background(), py, jobs.LibraryScanRequest{Path: mode}, make(chan struct{}), nil,
		)
		if plan != nil || cancelled || errPayload == nil || errPayload.Message != "The scan failed." {
			t.Errorf("%s plan event: plan=%v cancelled=%v err=%v", mode, plan, cancelled, errPayload)
		}
	}

	doneCh := make(chan *ErrorDetail, 1)
	go func() {
		_, _, _, ep := runDeepScanSubprocess(
			context.Background(), py, jobs.LibraryScanRequest{Path: "oversized"}, make(chan struct{}), nil,
		)
		doneCh <- ep
	}()
	select {
	case ep := <-doneCh:
		if ep == nil || ep.Code != "internal" {
			t.Fatalf("expected internal error on oversized line, got %v", ep)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("runDeepScanSubprocess hung on >16 MiB line instead of cancelling and reaping child")
	}
}
