package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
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
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

var (
	p4s4PNGBytes  = []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n', 0, 0, 0, 13, 'I', 'H', 'D', 'R'}
	p4s4JPEGBytes = []byte{0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 'J', 'F', 'I', 'F', 0x00, 0x01}
	p4s4WebPBytes = []byte{'R', 'I', 'F', 'F', 0x24, 0x00, 0x00, 0x00, 'W', 'E', 'B', 'P', 'V', 'P', '8', ' '}
)

type stubWorkflowPreflight struct {
	mu               sync.Mutex
	coverageCalls    int
	lastCoverageReq  jobs.JobCoverageRequest
	coverageFn       func(ctx context.Context, req jobs.JobCoverageRequest) (*jobs.CoverageOutcome, error)
	lastBatchCtx     jobs.PreflightContext
	batchFn          func(ctx context.Context, body map[string]any, allowOnlineOnly bool, digest string, pctx jobs.PreflightContext) (*jobs.PreparedAnalysisBatch, error)
	describeRerunFn  func(ctx context.Context, req jobs.RerunPlanRequest) (jobs.RerunDescription, error)
	lastPrepRerunReq jobs.PrepareRerunRequest
	prepareRerunFn   func(ctx context.Context, req jobs.PrepareRerunRequest) (*jobs.PreparedSubmission, error)
	lastAltReq       jobs.AlternateOutputRequest
	altOutFn         func(ctx context.Context, req jobs.AlternateOutputRequest) (*jobs.AlternateOutputResult, error)
}

func (s *stubWorkflowPreflight) ListOperations(_ context.Context, _ jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return []jobs.OperationSpec{}, nil
}

func (s *stubWorkflowPreflight) DescribeOperation(_ context.Context, op string, _ jobs.PreflightContext) (*jobs.OperationDescription, error) {
	return &jobs.OperationDescription{Op: op, Kind: jobs.KindJob, Certification: "Tested", Params: map[string]any{}}, nil
}

func (s *stubWorkflowPreflight) Estimate(_ context.Context, _ jobs.EstimateRequest) (*jobs.Estimate, error) {
	return readyEstimate(map[string]any{}), nil
}

func (s *stubWorkflowPreflight) PrepareSubmission(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindJob, Params: req.Params}, nil
}

func (s *stubWorkflowPreflight) JobCoverage(ctx context.Context, req jobs.JobCoverageRequest) (*jobs.CoverageOutcome, error) {
	s.mu.Lock()
	s.coverageCalls++
	s.lastCoverageReq = req
	fn := s.coverageFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	id, _ := req.Job["id"].(string)
	depth, breadth := 31.4, 99.1
	return &jobs.CoverageOutcome{
		Summary: &jobs.CoverageOutcomeSummary{
			JobID:       id,
			Scope:       "whole_file",
			MeanDepth:   &depth,
			Chromosomes: []jobs.CoverageOutcomeChromosome{{Name: "chr1", Depth: &depth, BreadthPct: &breadth}},
		},
	}, nil
}

func (s *stubWorkflowPreflight) PrepareAnalysisBatch(
	ctx context.Context,
	body map[string]any,
	allowOnlineOnly bool,
	digest string,
	pctx jobs.PreflightContext,
) (*jobs.PreparedAnalysisBatch, error) {
	s.mu.Lock()
	s.lastBatchCtx = pctx
	fn := s.batchFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, body, allowOnlineOnly, digest, pctx)
	}
	return &jobs.PreparedAnalysisBatch{}, nil
}

func (s *stubWorkflowPreflight) DescribeRerun(ctx context.Context, req jobs.RerunPlanRequest) (jobs.RerunDescription, error) {
	s.mu.Lock()
	fn := s.describeRerunFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	return &jobs.OfflineRerun{Kind: "offline"}, nil
}

func (s *stubWorkflowPreflight) PrepareRerun(ctx context.Context, req jobs.PrepareRerunRequest) (*jobs.PreparedSubmission, error) {
	s.mu.Lock()
	s.lastPrepRerunReq = req
	fn := s.prepareRerunFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	op, _ := req.Job["op"].(string)
	params, _ := req.Job["params"].(map[string]any)
	return &jobs.PreparedSubmission{Op: op, Kind: jobs.KindJob, Params: params}, nil
}

func (s *stubWorkflowPreflight) PrepareAlternateOutput(ctx context.Context, req jobs.AlternateOutputRequest) (*jobs.AlternateOutputResult, error) {
	s.mu.Lock()
	s.lastAltReq = req
	fn := s.altOutFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	return &jobs.AlternateOutputResult{Check: true, Estimate: readyEstimate(map[string]any{})}, nil
}

func setupP4S4ServerWithRemote(
	t *testing.T,
	cfg Config,
) (*Server, *http.Client, string, string, *http.Cookie) {
	t.Helper()
	wsDir := cfg.WorkspaceDir
	if wsDir == "" {
		wsDir = t.TempDir()
		cfg.WorkspaceDir = wsDir
	}
	if cfg.ConfigFilePath == "" {
		cfg.ConfigFilePath = filepath.Join(wsDir, "config.toml")
	}
	if cfg.SessionsFilePath == "" {
		cfg.SessionsFilePath = filepath.Join(wsDir, "remote-sessions.json")
	}
	fastCrypto := fastTestPasswordCrypto()
	hash, err := fastCrypto.HashPassword("p4s4-remote-pass-123")
	if err != nil {
		t.Fatal(err)
	}
	if err := auth.WriteRemoteAccessConfig(cfg.ConfigFilePath, true, hash); err != nil {
		t.Fatal(err)
	}
	cfg.APIToken = testDesktopToken
	cfg.PasswordCrypto = &fastCrypto
	cfg.ExtraHostnames = append(cfg.ExtraHostnames, "127.0.0.1")

	srv, err := New(cfg)
	if err != nil {
		t.Fatalf("New server: %v", err)
	}
	t.Cleanup(func() { _ = srv.Close() })

	desktopTS, _ := startDesktopTestServer(t, srv)
	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	t.Cleanup(remoteTS.Close)

	client := desktopTS.Client()
	loginReq, _ := http.NewRequest(http.MethodPost, remoteTS.URL+"/api/remote-access/login", strings.NewReader(`{"password":"p4s4-remote-pass-123"}`))
	loginReq.Header.Set("Content-Type", "application/json")
	loginResp, err := client.Do(loginReq)
	if err != nil {
		t.Fatal(err)
	}
	loginResp.Body.Close()
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login failed: %d", loginResp.StatusCode)
	}
	var remoteCookie *http.Cookie
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			remoteCookie = c
			break
		}
	}
	if remoteCookie == nil {
		t.Fatal("missing remote session cookie")
	}
	return srv, client, desktopTS.URL, remoteTS.URL, remoteCookie
}

func TestNativePersonPhotoRoutesDesktopAndRemotePrivacy(t *testing.T) {
	t.Parallel()
	tmp := realServerTempDir(t)
	libRoot := filepath.Join(tmp, "genomes")
	aliceDir := filepath.Join(libRoot, "Alice_Tester")
	bobDir := filepath.Join(libRoot, "Bob_Unreadable")
	carolDir := filepath.Join(libRoot, "Carol_Removed")
	for _, d := range []string{aliceDir, bobDir, carolDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	vcfContent := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	for _, d := range []string{aliceDir, bobDir, carolDir} {
		if err := os.WriteFile(filepath.Join(d, "sample.vcf"), vcfContent, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	// Seed fallback avatar.png for Alice, photo for Bob, photo for Carol.
	_ = os.WriteFile(filepath.Join(aliceDir, "avatar.png"), p4s4PNGBytes, 0o644)
	_ = os.WriteFile(filepath.Join(bobDir, "person_photo.jpg"), p4s4JPEGBytes, 0o644)
	_ = os.WriteFile(filepath.Join(carolDir, "person_photo.jpg"), p4s4JPEGBytes, 0o644)

	// Make Bob's genome-config.toml corrupt so CatalogUnreadable == true (withheld from remote).
	_ = os.WriteFile(filepath.Join(bobDir, "genome-config.toml"), []byte("[[[broken toml"), 0o644)

	// Mark Carol as removed in library.json.
	regPath := filepath.Join(tmp, "library.json")
	canonCarol, _ := filepath.EvalSymlinks(carolDir)
	carolID := library.PathID(canonCarol)
	regDoc := map[string]any{
		"revision":    "rev-1",
		"assignments": map[string]any{},
		"people": map[string]any{
			carolID: map[string]any{"removed": true},
		},
		"visibility": map[string]any{},
		"origins":    map[string]any{},
	}
	regRaw, _ := json.Marshal(regDoc)
	if err := os.WriteFile(regPath, regRaw, 0o600); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: regPath,
	})
	snap, err := libSvc.Snapshot(context.Background(), library.SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	var aliceID, bobID string
	for _, p := range snap.People {
		if strings.Contains(p.Name, "Alice") {
			aliceID = p.ID
		}
		if strings.Contains(p.Name, "Bob") {
			bobID = p.ID
		}
	}
	if aliceID == "" || bobID == "" {
		t.Fatalf("missing Alice/Bob IDs in snapshot: %+v", snap.People)
	}

	srv, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeLibrary: libSvc,
	})

	// 1. Desktop GET /v1/library/people/{alice}/photo serves avatar.png with ETag + nosniff + 304.
	req, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+aliceID+"/photo?v=1&size=64", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("Content-Type") != "image/png" ||
		resp.Header.Get("X-Content-Type-Options") != "nosniff" || !bytes.Equal(body, p4s4PNGBytes) {
		t.Fatalf("desktop GET photo failed: status=%d ct=%q nosniff=%q len=%d", resp.StatusCode, resp.Header.Get("Content-Type"), resp.Header.Get("X-Content-Type-Options"), len(body))
	}
	etag := resp.Header.Get("ETag")
	if etag == "" {
		t.Fatal("expected non-empty ETag on photo response")
	}

	// If-None-Match -> 304 Not Modified with empty body.
	condReq, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+aliceID+"/photo", nil)
	condReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	condReq.Header.Set("If-None-Match", etag)
	condResp, err := client.Do(condReq)
	if err != nil {
		t.Fatal(err)
	}
	condBody, _ := io.ReadAll(condResp.Body)
	condResp.Body.Close()
	if condResp.StatusCode != http.StatusNotModified || len(condBody) != 0 {
		t.Fatalf("expected 304 empty body, got %d len=%d", condResp.StatusCode, len(condBody))
	}

	// 2. Desktop POST upload (JPEG) on /v1/library/people/{alice}/photo + PUT upload (WebP) on /api/next/people/{alice}/photo.
	upReq, _ := http.NewRequest(http.MethodPost, desktopBase+"/v1/library/people/"+aliceID+"/photo", bytes.NewReader(p4s4JPEGBytes))
	upReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	upReq.Header.Set("Content-Type", "image/jpeg")
	upResp, err := client.Do(upReq)
	if err != nil {
		t.Fatal(err)
	}
	upBody, _ := io.ReadAll(upResp.Body)
	upResp.Body.Close()
	if upResp.StatusCode != http.StatusOK || !strings.Contains(string(upBody), `"person_photo.jpg"`) {
		t.Fatalf("POST photo upload failed: %d %s", upResp.StatusCode, upBody)
	}

	putReq, _ := http.NewRequest(http.MethodPut, desktopBase+"/api/next/people/"+aliceID+"/photo", bytes.NewReader(p4s4WebPBytes))
	putReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	putReq.Header.Set("Content-Type", "image/webp")
	putResp, err := client.Do(putReq)
	if err != nil {
		t.Fatal(err)
	}
	putBody, _ := io.ReadAll(putResp.Body)
	putResp.Body.Close()
	if putResp.StatusCode != http.StatusOK || !strings.Contains(string(putBody), `"person_photo.webp"`) {
		t.Fatalf("PUT photo upload failed: %d %s", putResp.StatusCode, putBody)
	}

	// Reject SVG upload with 415 unsupported_media_type.
	svgReq, _ := http.NewRequest(http.MethodPost, desktopBase+"/v1/library/people/"+aliceID+"/photo", strings.NewReader(`<svg xmlns="http://www.w3.org/2000/svg"/>`))
	svgReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	svgReq.Header.Set("Content-Type", "image/png")
	svgResp, _ := client.Do(svgReq)
	svgResp.Body.Close()
	if svgResp.StatusCode != http.StatusUnsupportedMediaType {
		t.Fatalf("expected 415 for SVG upload, got %d", svgResp.StatusCode)
	}

	// Test via direct handler call so net/http client doesn't choke on mismatched ContentLength.
	bigRec := httptest.NewRecorder()
	bigTestReq := httptest.NewRequest(http.MethodPost, "/v1/library/people/"+aliceID+"/photo", bytes.NewReader(p4s4PNGBytes))
	bigTestReq.Host = "127.0.0.1:8080"
	bigTestReq.RemoteAddr = "127.0.0.1:54321"
	bigTestReq.ContentLength = (20 << 20) + 1
	bigTestReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	bigTestReq.Header.Set("Content-Type", "image/png")
	srv.Handler().ServeHTTP(bigRec, auth.WithLocalPort(bigTestReq, 8080))
	if bigRec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("expected 413 too_large for >20 MiB upload, got %d %s", bigRec.Code, bigRec.Body.String())
	}

	// 3. Authenticated remote session: GET Alice -> 200 WebP + ETag/304.
	remGet, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+aliceID+"/photo?v=2&size=256&ignored=1", nil)
	remGet.AddCookie(remoteCookie)
	remResp, err := client.Do(remGet)
	if err != nil {
		t.Fatal(err)
	}
	remBytes, _ := io.ReadAll(remResp.Body)
	remResp.Body.Close()
	if remResp.StatusCode != http.StatusOK || remResp.Header.Get("Content-Type") != "image/webp" || !bytes.Equal(remBytes, p4s4WebPBytes) {
		t.Fatalf("remote GET Alice photo failed: %d ct=%q len=%d", remResp.StatusCode, remResp.Header.Get("Content-Type"), len(remBytes))
	}
	remCond, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+aliceID+"/photo", nil)
	remCond.AddCookie(remoteCookie)
	remCond.Header.Set("If-None-Match", remResp.Header.Get("ETag"))
	remCondResp, _ := client.Do(remCond)
	remCondResp.Body.Close()
	if remCondResp.StatusCode != http.StatusNotModified {
		t.Fatalf("remote If-None-Match expected 304, got %d", remCondResp.StatusCode)
	}

	// Remote POST, PUT, DELETE MUST be denied with 403!
	for _, m := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		for _, target := range []string{"/api/next/people/" + aliceID + "/photo", "/v1/library/people/" + aliceID + "/photo"} {
			var bodyR io.Reader
			if m != http.MethodDelete {
				bodyR = bytes.NewReader(p4s4PNGBytes)
			}
			rReq, _ := http.NewRequest(m, remoteBase+target, bodyR)
			rReq.AddCookie(remoteCookie)
			if m != http.MethodDelete {
				rReq.Header.Set("Content-Type", "image/png")
			}
			rResp, _ := client.Do(rReq)
			rResp.Body.Close()
			if rResp.StatusCode != http.StatusForbidden {
				t.Fatalf("remote %s %s must return 403, got %d", m, target, rResp.StatusCode)
			}
		}
	}

	// 4. Remote privacy fail-closed: Bob (CatalogUnreadable) and Carol (removed) MUST return 404 remotely!
	// Desktop can still view Bob's photo, but remote MUST withhold it.
	deskBob, _ := http.NewRequest(http.MethodGet, desktopBase+"/v1/library/people/"+bobID+"/photo", nil)
	deskBob.Header.Set(auth.APITokenHeader, testDesktopToken)
	deskBobResp, _ := client.Do(deskBob)
	deskBobResp.Body.Close()
	if deskBobResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop GET Bob photo expected 200, got %d", deskBobResp.StatusCode)
	}
	for _, hiddenID := range []string{bobID, carolID} {
		remHidden, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+hiddenID+"/photo", nil)
		remHidden.AddCookie(remoteCookie)
		remHiddenResp, _ := client.Do(remHidden)
		remHiddenResp.Body.Close()
		if remHiddenResp.StatusCode != http.StatusNotFound {
			t.Fatalf("remote GET withheld/removed person %s photo expected 404, got %d", hiddenID, remHiddenResp.StatusCode)
		}
	}

	// 5. Desktop DELETE removes person_photo.webp and falls back to avatar.png.
	delReq, _ := http.NewRequest(http.MethodDelete, desktopBase+"/v1/library/people/"+aliceID+"/photo", nil)
	delReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	delResp, _ := client.Do(delReq)
	delBody, _ := io.ReadAll(delResp.Body)
	delResp.Body.Close()
	if delResp.StatusCode != http.StatusOK || !strings.Contains(string(delBody), `"removed":true`) || !strings.Contains(string(delBody), `"avatar.png"`) {
		t.Fatalf("DELETE photo failed: %d %s", delResp.StatusCode, delBody)
	}

	// 6. Corrupt library.json -> remote GET MUST fail closed with 503 service_unavailable!
	if err := os.WriteFile(regPath, []byte("{corrupt json"), 0o600); err != nil {
		t.Fatal(err)
	}
	libSvc.Invalidate()
	remCorrupt, _ := http.NewRequest(http.MethodGet, remoteBase+"/api/next/people/"+aliceID+"/photo", nil)
	remCorrupt.AddCookie(remoteCookie)
	remCorruptResp, _ := client.Do(remCorrupt)
	remCorruptResp.Body.Close()
	if remCorruptResp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("remote GET with corrupt library.json expected 503 fail-closed, got %d", remCorruptResp.StatusCode)
	}
}

func wgseFP1ForBytes(data []byte) string {
	h := sha256.New()
	_, _ = fmt.Fprintf(h, "wgse-fp1\x00%d\x00", len(data))
	h.Write(data)
	return "wgse-fp1:" + hex.EncodeToString(h.Sum(nil))
}

func TestNativeJobCoveragePinnedIdentityOnlineOnlyAndRemoteDenial(t *testing.T) {
	t.Parallel()
	tmp := realServerTempDir(t)
	allowedDir := filepath.Join(tmp, "genomes")
	jobsDir := filepath.Join(tmp, "jobs")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	bamPath := filepath.Join(allowedDir, "sample.bam")
	bamData := []byte("BAM-ALIGNMENT-PAYLOAD-123456")
	if err := os.WriteFile(bamPath, bamData, 0o644); err != nil {
		t.Fatal(err)
	}
	bamInfo, _ := os.Stat(bamPath)

	binsPath := filepath.Join(allowedDir, "sample_bins.tsv")
	binsData := []byte("Seq Name\tModel Len\tModel N Len\tDepth 0 fraction\tDepth 1-3 fraction\tDepth 4-7 fraction\tDepth 8+ fraction\nchr1\t1000\t0\t0.1\t0.2\t0.3\t0.4\n")
	if err := os.WriteFile(binsPath, binsData, 0o644); err != nil {
		t.Fatal(err)
	}
	binsInfo, _ := os.Stat(binsPath)

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			if spec.Request.Op == "reads/index" {
				return map[string]any{"schema": "wgsextract.result/1", "command": "reads index", "status": "ok", "exit_code": 0}
			}
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "qc coverage",
				"status":    "ok",
				"exit_code": 0,
				"inputs": []any{
					map[string]any{
						"role":        "input",
						"kind":        "bam",
						"path":        bamPath,
						"exists":      true,
						"size_bytes":  bamInfo.Size(),
						"mtime":       bamInfo.ModTime().UTC().Format(time.RFC3339Nano),
						"fingerprint": wgseFP1ForBytes(bamData),
					},
				},
				"outputs": []any{
					map[string]any{
						"role":        "coverage_bins",
						"kind":        "tsv",
						"path":        binsPath,
						"exists":      true,
						"size_bytes":  binsInfo.Size(),
						"mtime":       binsInfo.ModTime().UTC().Format(time.RFC3339Nano),
						"fingerprint": wgseFP1ForBytes(binsData),
					},
				},
				"metrics": map[string]any{"ard_mapped": 31.4},
			}
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	covSnap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "qc/coverage",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": bamPath, "bins": true},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), covSnap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	idxSnap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "reads/index",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": bamPath},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), idxSnap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	var onlineFlag atomic.Int32 // 0=none, 1=bam online-only, 2=bins online-only
	wf := &stubWorkflowPreflight{
		coverageFn: func(_ context.Context, req jobs.JobCoverageRequest) (*jobs.CoverageOutcome, error) {
			id, _ := req.Job["id"].(string)
			depth := 31.4
			out := &jobs.CoverageOutcome{
				Summary: &jobs.CoverageOutcomeSummary{
					JobID: id, Scope: "whole_file", MeanDepth: &depth, Chromosomes: []jobs.CoverageOutcomeChromosome{},
				},
			}
			if req.BinsIdentity != nil {
				out.Bands = &jobs.CoverageBands{NGapsExcluded: false, Rows: []jobs.CoverageBandRow{{Name: "chr1", Fractions: []float64{0.1, 0.2, 0.3, 0.4}}}}
			} else {
				unavailable := true
				out.BandsUnavailable = &unavailable
			}
			return out, nil
		},
	}

	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:   mgr,
		PreflightEvaluator: wf,
		PreflightAllowed:   []string{allowedDir},
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			switch onlineFlag.Load() {
			case 1:
				return filepath.Base(p) == "sample.bam", nil
			case 2:
				return filepath.Base(p) == "sample_bins.tsv", nil
			default:
				return false, nil
			}
		},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Desktop GET /api/next/jobs/{id}/coverage & /v1/jobs/{id}/coverage pass pinned ExpectedIdentity + BinsIdentity.
	for _, endpoint := range []string{
		"/api/next/jobs/" + covSnap.ID() + "/coverage",
		"/v1/jobs/" + covSnap.ID() + "/coverage",
	} {
		resp, body := doJSON(t, client, http.MethodGet, desktopBase+endpoint, nil, desktopHdr)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s = %d %v", endpoint, resp.StatusCode, body)
		}
		if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "CoverageOutcome", decodeJSONUseNumber(t, body)); err != nil {
			t.Fatalf("GET %s invalid coverage: %v", endpoint, err)
		}
		if body["bands"] == nil {
			t.Fatalf("expected bands on %s, got %v", endpoint, body)
		}
	}
	wf.mu.Lock()
	lastReq := wf.lastCoverageReq
	wf.mu.Unlock()
	if lastReq.Context.ExpectedIdentity == nil || lastReq.Context.ExpectedIdentity.Size != bamInfo.Size() {
		t.Fatalf("expected pinned alignment ExpectedIdentity, got %+v", lastReq.Context.ExpectedIdentity)
	}
	if lastReq.BinsIdentity == nil || lastReq.BinsIdentity.Size != binsInfo.Size() {
		t.Fatalf("expected pinned BinsIdentity, got %+v", lastReq.BinsIdentity)
	}

	// 2. Non-coverage job -> 404 no_coverage_result.
	resp, body := doJSON(t, client, http.MethodGet, desktopBase+"/v1/jobs/"+idxSnap.ID()+"/coverage", nil, desktopHdr)
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("non-coverage job expected 404, got %d %v", resp.StatusCode, body)
	}

	// 3. Online-only bins TSV -> returns 200 with bands_unavailable: true (BinsIdentity nil).
	onlineFlag.Store(2)
	resp, body = doJSON(t, client, http.MethodGet, desktopBase+"/api/next/jobs/"+covSnap.ID()+"/coverage", nil, desktopHdr)
	if resp.StatusCode != http.StatusOK || body["bands_unavailable"] != true {
		t.Fatalf("online-only bins expected 200 bands_unavailable=true, got %d %v", resp.StatusCode, body)
	}

	if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "CoverageOutcome", decodeJSONUseNumber(t, body)); err != nil {
		t.Fatalf("unavailable bands response: %v", err)
	}

	// 4. Online-only alignment input -> 409 file_online_only BEFORE invoking JobCoverage!
	wf.mu.Lock()
	callsBefore := wf.coverageCalls
	wf.mu.Unlock()
	onlineFlag.Store(1)
	resp, body = doJSON(t, client, http.MethodGet, desktopBase+"/api/next/jobs/"+covSnap.ID()+"/coverage", nil, desktopHdr)
	if resp.StatusCode != http.StatusConflict || body["code"] != "file_online_only" {
		t.Fatalf("online-only alignment expected 409 file_online_only, got %d %v", resp.StatusCode, body)
	}
	wf.mu.Lock()
	callsAfter := wf.coverageCalls
	wf.mu.Unlock()
	if callsAfter != callsBefore {
		t.Fatalf("JobCoverage must not be invoked when alignment is online-only (calls %d -> %d)", callsBefore, callsAfter)
	}
	onlineFlag.Store(0)

	// 5. Authenticated remote session MUST be denied fail-closed with 403 on BOTH /api/next and /v1 coverage!
	for _, endpoint := range []string{
		"/api/next/jobs/" + covSnap.ID() + "/coverage",
		"/v1/jobs/" + covSnap.ID() + "/coverage",
	} {
		remReq, _ := http.NewRequest(http.MethodGet, remoteBase+endpoint, nil)
		remReq.AddCookie(remoteCookie)
		remResp, _ := client.Do(remReq)
		remRaw, _ := io.ReadAll(remResp.Body)
		remResp.Body.Close()
		if remResp.StatusCode != http.StatusForbidden {
			t.Fatalf("remote GET %s must return 403 fail-closed, got %d %s", endpoint, remResp.StatusCode, remRaw)
		}
		if strings.Contains(string(remRaw), allowedDir) {
			t.Fatalf("remote coverage error leaked host path: %s", remRaw)
		}
	}

	// 6. Modified alignment input -> 409 coverage_source_unverified.
	if err := os.WriteFile(bamPath, []byte("TAMPERED-BAM-BYTES-LONGER"), 0o644); err != nil {
		t.Fatal(err)
	}
	resp, body = doJSON(t, client, http.MethodGet, desktopBase+"/api/next/jobs/"+covSnap.ID()+"/coverage", nil, desktopHdr)
	if resp.StatusCode != http.StatusConflict || body["code"] != "coverage_source_unverified" {
		t.Fatalf("modified alignment expected 409 coverage_source_unverified, got %d %v", resp.StatusCode, body)
	}
}

func TestNativeAnalysisBatchConsentAtomicityAndDenial(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "genomes")
	outDir := filepath.Join(allowedDir, "out")
	jobsDir := filepath.Join(tmp, "jobs")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatal(err)
	}
	inFile := filepath.Join(allowedDir, "cloud_sample.bam")
	if err := os.WriteFile(inFile, []byte("BAM"), 0o644); err != nil {
		t.Fatal(err)
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			return map[string]any{"schema": "wgsextract.result/1", "command": spec.Request.Op, "status": "ok", "exit_code": 0}
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	expectedDigest := jobs.ComputeOnlineOnlyDigest([]string{inFile})
	id1 := "11111111-1111-4111-8111-111111111111"
	id2 := "22222222-2222-4222-8222-222222222222"
	id3 := "33333333-3333-4333-8333-333333333333"

	var requireOnline atomic.Bool
	requireOnline.Store(true)

	wf := &stubWorkflowPreflight{
		batchFn: func(_ context.Context, body map[string]any, _ bool, _ string, _ jobs.PreflightContext) (*jobs.PreparedAnalysisBatch, error) {
			rawJobs, _ := body["jobs"].([]any)
			opName, _ := body["op"].(string)
			members := make([]jobs.PreparedBatchMember, 0, len(rawJobs))
			for _, item := range rawJobs {
				m, _ := item.(map[string]any)
				id, _ := m["id"].(string)
				op := opName
				if op == "" {
					op, _ = m["op"].(string)
				}
				members = append(members, jobs.PreparedBatchMember{
					ID: id,
					PreparedSubmission: jobs.PreparedSubmission{
						Op:           op,
						Kind:         jobs.KindJob,
						Params:       map[string]any{"input": inFile, "outdir": outDir, "network": "off"},
						Outdir:       outDir,
						WriteFolders: []string{outDir},
					},
				})
			}
			res := &jobs.PreparedAnalysisBatch{Members: members}
			if requireOnline.Load() {
				res.OnlineOnlyFiles = []string{"cloud_sample.bam"}
				res.OnlineOnlyKeys = []string{inFile}
				res.OnlineOnlyDigest = expectedDigest
			}
			return res, nil
		},
	}

	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:     mgr,
		PreflightEvaluator:   wf,
		PreflightAllowed:     []string{allowedDir},
		EffectiveNetworkMode: func() string { return "full" }, // batch must STILL force "off"!
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	batchBody := map[string]any{
		"op": "lineage/y",
		"jobs": []any{
			map[string]any{"id": id1, "params": map[string]any{"input": inFile, "outdir": outDir, "network": "full"}},
			map[string]any{"id": id2, "params": map[string]any{"input": inFile, "outdir": outDir}},
		},
	}

	// 1. Reject disallowed top-level allow_network key with 400 usage.
	badBody := map[string]any{"op": "lineage/y", "allow_network": true, "jobs": batchBody["jobs"]}
	resp, _ := doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/analysis-batch", badBody, desktopHdr)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for allow_network top-level field, got %d", resp.StatusCode)
	}

	// 2. Without online-only approval -> 409 file_online_only with digest and 0 jobs admitted.
	resp, payload := doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/analysis-batch", batchBody, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 file_online_only without approval, got %d %v", resp.StatusCode, payload)
	}
	oo, _ := payload["online_only"].(map[string]any)
	if oo["digest"] != expectedDigest {
		t.Fatalf("expected union digest %q, got %v", expectedDigest, payload)
	}
	if len(mgr.Summaries("")) != 0 {
		t.Fatalf("expected 0 jobs admitted on 409, got %d", len(mgr.Summaries("")))
	}
	// Verify batch preflight forced pctx.Network == "off" despite EffectiveNetworkMode() == "full".
	wf.mu.Lock()
	batchNet := wf.lastBatchCtx.Network
	wf.mu.Unlock()
	if batchNet != "off" {
		t.Fatalf("analysis batch must force pctx.Network=off, got %q", batchNet)
	}

	// 3. Wrong online_only_digest -> 409 and 0 jobs admitted.
	wrongDigest := strings.Repeat("0", 64)
	resp, _ = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/analysis-batch?allow_online_only=1&online_only_digest="+wrongDigest, batchBody, desktopHdr)
	if resp.StatusCode != http.StatusConflict || len(mgr.Summaries("")) != 0 {
		t.Fatalf("wrong digest must return 409 with 0 jobs, got %d jobs=%d", resp.StatusCode, len(mgr.Summaries("")))
	}

	// 4. Exact online_only_digest -> 202 and BOTH jobs admitted atomically with BatchMember=true and batch origin.
	resp, payload = doJSON(t, client, http.MethodPost, desktopBase+"/api/next/jobs/analysis-batch?allow_online_only=1&online_only_digest="+expectedDigest, batchBody, desktopHdr)
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("expected 202 for approved analysis batch, got %d %v", resp.StatusCode, payload)
	}
	ids, _ := payload["ids"].([]any)
	if len(ids) != 2 || ids[0] != id1 || ids[1] != id2 {
		t.Fatalf("unexpected admitted ids: %v", payload)
	}
	snap1, err := mgr.Get(id1)
	if err != nil {
		t.Fatal(err)
	}
	v1 := snap1.View(jobs.ViewOptions{Full: true})
	if !v1.BatchMember || v1.Origin == nil || v1.Origin.Surface != "batch" || v1.Origin.Position == nil || *v1.Origin.Position != 1 || v1.Origin.Total == nil || *v1.Origin.Total != 2 {
		t.Fatalf("unexpected batch job metadata: %+v", v1)
	}
	_, _ = mgr.Wait(context.Background(), id1, 5*time.Second)
	_, _ = mgr.Wait(context.Background(), id2, 5*time.Second)

	// 5. Atomic rollback when second member collides with already-used ID (id3 must NOT be admitted!).
	requireOnline.Store(false)
	collideBody := map[string]any{
		"op": "lineage/y",
		"jobs": []any{
			map[string]any{"id": id3, "params": map[string]any{"input": inFile, "outdir": outDir}},
			map[string]any{"id": id1, "params": map[string]any{"input": inFile, "outdir": outDir}},
		},
	}
	resp, _ = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/analysis-batch", collideBody, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 job_id_in_use for colliding batch, got %d", resp.StatusCode)
	}
	if _, err := mgr.Get(id3); err == nil {
		t.Fatal("atomic batch rollback failed: id3 must not be admitted when id1 collides")
	}

	// 6. Remote session MUST be denied with 403 on both /v1 and /api/next analysis-batch!
	for _, ep := range []string{"/v1/jobs/analysis-batch", "/api/next/jobs/analysis-batch"} {
		remReq, _ := http.NewRequest(http.MethodPost, remoteBase+ep, strings.NewReader(`{"op":"lineage/y","jobs":[]}`))
		remReq.Header.Set("Content-Type", "application/json")
		remReq.AddCookie(remoteCookie)
		remResp, _ := client.Do(remReq)
		remResp.Body.Close()
		if remResp.StatusCode != http.StatusForbidden {
			t.Fatalf("remote POST %s must return 403, got %d", ep, remResp.StatusCode)
		}
	}
}

func TestNativeGuardedRerunAndAlternateOutputConsentAndDenial(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	allowedDir := filepath.Join(tmp, "genomes")
	origOut := filepath.Join(allowedDir, "orig_out")
	altOut := filepath.Join(allowedDir, "alt_out")
	jobsDir := filepath.Join(tmp, "jobs")
	for _, d := range []string{origOut, altOut} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	inFile := filepath.Join(allowedDir, "sample.bam")
	if err := os.WriteFile(inFile, []byte("BAM"), 0o644); err != nil {
		t.Fatal(err)
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			return map[string]any{"schema": "wgsextract.result/1", "command": spec.Request.Op, "status": "ok", "exit_code": 0}
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	origSnap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "reads/sort",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": inFile, "outdir": origOut, "network": "full", "download": true},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), origSnap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	planHash := strings.Repeat("a", 64)
	onlineDigest := jobs.ComputeOnlineOnlyDigest([]string{inFile})

	var (
		netModeMu  sync.Mutex
		netMode    = "off"
		planKindMu sync.Mutex
		planKind   = "offline" // "offline" | "public-download" | "online-only"
	)

	wf := &stubWorkflowPreflight{
		describeRerunFn: func(_ context.Context, _ jobs.RerunPlanRequest) (jobs.RerunDescription, error) {
			planKindMu.Lock()
			pk := planKind
			planKindMu.Unlock()
			switch pk {
			case "public-download":
				return &jobs.DownloadRerun{Kind: "public-download",
					Plan:          planHash,
					Origins:       []string{"https://downloads.example.org"},
					Files:         []string{"ref.fa.gz"},
					Folders:       []string{origOut},
					DownloadBytes: new(float64(1024)),
				}, nil
			case "online-only":
				return nil, &jobs.RequestError{
					Status:  http.StatusConflict,
					Code:    "file_online_only",
					Message: "Make sample.bam available on this device first.",
					OnlineOnly: &jobs.OnlineOnlyDisclosure{
						Files:      []string{"sample.bam"},
						References: []string{},
						Digest:     onlineDigest,
					},
				}
			default:
				return &jobs.OfflineRerun{Kind: "offline"}, nil
			}
		},
		prepareRerunFn: func(_ context.Context, req jobs.PrepareRerunRequest) (*jobs.PreparedSubmission, error) {
			sub := &jobs.PreparedSubmission{
				Op:           "reads/sort",
				Kind:         jobs.KindJob,
				Params:       map[string]any{"input": inFile, "outdir": origOut, "network": req.Context.Network},
				Outdir:       origOut,
				WriteFolders: []string{origOut},
			}
			if req.Plan != "" {
				p := req.Plan
				sub.ApprovedDownloadPlan = &p
			}
			planKindMu.Lock()
			pk := planKind
			planKindMu.Unlock()
			if pk == "online-only" {
				sub.OnlineOnlyFiles = []string{"sample.bam"}
				sub.OnlineOnlyKeys = []string{inFile}
				sub.OnlineOnlyDigest = onlineDigest
			}
			return sub, nil
		},
		altOutFn: func(_ context.Context, req jobs.AlternateOutputRequest) (*jobs.AlternateOutputResult, error) {
			if req.Check {
				return &jobs.AlternateOutputResult{
					Check:    true,
					Estimate: readyEstimate(map[string]any{"outdir": req.Outdir}),
				}, nil
			}
			return &jobs.AlternateOutputResult{
				Check: false,
				Submission: &jobs.PreparedSubmission{
					Op:           "reads/sort",
					Kind:         jobs.KindJob,
					Params:       map[string]any{"input": inFile, "outdir": req.Outdir, "network": "off"},
					Outdir:       req.Outdir,
					WriteFolders: []string{req.Outdir},
				},
			}, nil
		},
	}

	_, client, desktopBase, remoteBase, remoteCookie := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:   mgr,
		PreflightEvaluator: wf,
		PreflightAllowed:   []string{allowedDir},
		EffectiveNetworkMode: func() string {
			netModeMu.Lock()
			defer netModeMu.Unlock()
			return netMode
		},
	})
	desktopHdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Offline rerun via POST /api/next/jobs/{id}/rerun forces Offline=true & pctx.Network="off" (never carries stale "full").
	resp, body := doJSON(t, client, http.MethodPost, desktopBase+"/api/next/jobs/"+origSnap.ID()+"/rerun", map[string]any{"resume": false}, desktopHdr)
	if resp.StatusCode != http.StatusAccepted || body["rerun_of"] != origSnap.ID() {
		t.Fatalf("offline rerun via /api/next failed: %d %v", resp.StatusCode, body)
	}
	if newID, ok := body["id"].(string); ok {
		_, _ = mgr.Wait(context.Background(), newID, 5*time.Second)
	}
	wf.mu.Lock()
	prepOffline := wf.lastPrepRerunReq
	wf.mu.Unlock()
	if !prepOffline.Offline || prepOffline.Context.Network != "off" {
		t.Fatalf("offline rerun leaked network mode: offline=%v net=%q", prepOffline.Offline, prepOffline.Context.Network)
	}

	// 2. Public-download guarded rerun: blocked when networkMode == "off".
	planKindMu.Lock()
	planKind = "public-download"
	planKindMu.Unlock()

	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{"resume": true}, desktopHdr)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 job_network_blocked when networkMode=off, got %d %v", resp.StatusCode, body)
	}
	if errMap, _ := body["error"].(map[string]any); errMap["code"] != "job_network_blocked" {
		t.Fatalf("unexpected blocked error: %v", body)
	}

	// 3. When networkMode == "low": first request issues single-use approval ticket (409 job_network_consent_required).
	netModeMu.Lock()
	netMode = "low"
	netModeMu.Unlock()
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{"resume": true}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 consent required, got %d %v", resp.StatusCode, body)
	}
	consent, _ := body["consent"].(map[string]any)
	ticket, _ := consent["approval"].(string)
	if ticket == "" || consent["mode"] != "low" {
		t.Fatalf("expected approval ticket in mode=low, got %v", body)
	}

	// Submitting WITH ticket -> 202 with Network="low", AllowLargeDownload=true, ApprovedDownloadPlan=planHash.
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{
		"resume":   true,
		"approval": ticket,
	}, desktopHdr)
	if resp.StatusCode != http.StatusAccepted || body["rerun_of"] != origSnap.ID() {
		t.Fatalf("approved download rerun failed: %d %v", resp.StatusCode, body)
	}
	if newID, ok := body["id"].(string); ok {
		_, _ = mgr.Wait(context.Background(), newID, 5*time.Second)
	}
	wf.mu.Lock()
	prepDL := wf.lastPrepRerunReq
	wf.mu.Unlock()
	if prepDL.Network != "low" || !prepDL.AllowLargeDownload || prepDL.Plan != planHash {
		t.Fatalf("unexpected download rerun dispatch: %+v", prepDL)
	}

	// Replaying the SAME consumed ticket MUST be refused (409 with a fresh ticket, never silently re-admitted)!
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{
		"resume":   true,
		"approval": ticket,
	}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("replaying consumed rerun approval must return 409, got %d %v", resp.StatusCode, body)
	}
	consent2, _ := body["consent"].(map[string]any)
	ticket2, _ := consent2["approval"].(string)
	if ticket2 == "" || ticket2 == ticket {
		t.Fatalf("expected fresh ticket on replay, got %v", body)
	}

	// Changing network mode from "low" -> "full" invalidates ticket2!
	netModeMu.Lock()
	netMode = "full"
	netModeMu.Unlock()
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{
		"resume":   true,
		"approval": ticket2,
	}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("network mode change must invalidate approval ticket (409), got %d %v", resp.StatusCode, body)
	}

	// 4. Online-only rerun consent: refuses without digest, refuses wrong digest, accepts exact digest!
	planKindMu.Lock()
	planKind = "online-only"
	planKindMu.Unlock()
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{"resume": false}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("online-only rerun without consent expected 409, got %d %v", resp.StatusCode, body)
	}
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{
		"resume":           false,
		"allowOnlineOnly":  true,
		"onlineOnlyDigest": strings.Repeat("f", 64),
	}, desktopHdr)
	if resp.StatusCode != http.StatusConflict {
		t.Fatalf("online-only rerun with wrong digest expected 409, got %d %v", resp.StatusCode, body)
	}
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/rerun", map[string]any{
		"resume":           false,
		"allowOnlineOnly":  true,
		"onlineOnlyDigest": onlineDigest,
	}, desktopHdr)
	if resp.StatusCode != http.StatusAccepted {
		t.Fatalf("online-only rerun with exact digest expected 202, got %d %v", resp.StatusCode, body)
	}
	if newID, ok := body["id"].(string); ok {
		_, _ = mgr.Wait(context.Background(), newID, 5*time.Second)
	}

	// 5. Alternate output: ?check=1 returns 200 estimate without submitting; submit requires X-WGSE-Job-ID and runs offline.
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/alternate-output?check=1", map[string]any{"outdir": altOut}, desktopHdr)
	if resp.StatusCode != http.StatusOK || body["ready"] != true {
		t.Fatalf("alternate-output check=1 failed: %d %v", resp.StatusCode, body)
	}

	// Missing X-WGSE-Job-ID -> 400 invalid_job_id.
	resp, _ = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/alternate-output", map[string]any{"outdir": altOut}, desktopHdr)
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("alternate-output without X-WGSE-Job-ID expected 400, got %d", resp.StatusCode)
	}

	altJobID := "44444444-4444-4444-8444-444444444444"
	altHdr := map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"X-WGSE-Job-ID":     altJobID,
	}
	resp, body = doJSON(t, client, http.MethodPost, desktopBase+"/v1/jobs/"+origSnap.ID()+"/alternate-output", map[string]any{"outdir": altOut}, altHdr)
	if resp.StatusCode != http.StatusAccepted || body["id"] != altJobID || body["rerun_of"] != origSnap.ID() {
		t.Fatalf("alternate-output submit failed: %d %v", resp.StatusCode, body)
	}
	_, _ = mgr.Wait(context.Background(), altJobID, 5*time.Second)
	wf.mu.Lock()
	altNet := wf.lastAltReq.Context.Network
	wf.mu.Unlock()
	if altNet != "off" {
		t.Fatalf("alternate-output must force pctx.Network=off, got %q", altNet)
	}

	// 6. Remote session MUST be denied with 403 on rerun and alternate-output!
	for _, ep := range []string{
		"/v1/jobs/" + origSnap.ID() + "/rerun",
		"/api/next/jobs/" + origSnap.ID() + "/rerun",
		"/v1/jobs/" + origSnap.ID() + "/alternate-output",
		"/api/next/jobs/" + origSnap.ID() + "/alternate-output",
	} {
		remReq, _ := http.NewRequest(http.MethodPost, remoteBase+ep, strings.NewReader(`{"resume":false}`))
		remReq.Header.Set("Content-Type", "application/json")
		remReq.AddCookie(remoteCookie)
		remResp, _ := client.Do(remReq)
		remResp.Body.Close()
		if remResp.StatusCode != http.StatusForbidden {
			t.Fatalf("remote POST %s must return 403, got %d", ep, remResp.StatusCode)
		}
	}
}

func TestHybridModePreservesUpstreamFallbackForP4S4Routes(t *testing.T) {
	t.Parallel()
	var hits atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		switch {
		case strings.HasSuffix(r.URL.Path, "/photo"):
			w.Header().Set("Content-Type", "image/png")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(p4s4PNGBytes)
		case strings.HasSuffix(r.URL.Path, "/coverage"):
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"summary": map[string]any{"job_id": "up", "scope": "whole_file", "sampled": false, "chromosomes": []any{}}})
		case strings.HasSuffix(r.URL.Path, "/alternate-output"):
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"ready": true, "proxied": true})
		default:
			http.NotFound(w, r)
		}
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	root := t.TempDir()
	libSvc := library.NewService(library.Options{AllowedRoots: []string{root}})
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir()}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		UpstreamURL:        upURL,
		UpstreamToken:      "hybrid-secret",
		NativeLibrary:      libSvc,
		NativeJobManager:   mgr,
		PreflightEvaluator: &stubWorkflowPreflight{},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	personID := strings.Repeat("b", 32)
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/library/people/"+personID+"/photo", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, _ := ts.Client().Do(req)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("hybrid photo fallback failed: %d", resp.StatusCode)
	}

	covResp, _ := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/api/next/jobs/job-1/coverage", nil, hdr)
	if covResp.StatusCode != http.StatusOK {
		t.Fatalf("hybrid coverage fallback failed: %d", covResp.StatusCode)
	}

	altResp, altBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/v1/jobs/job-1/alternate-output?check=1", map[string]any{"outdir": root}, hdr)
	if altResp.StatusCode != http.StatusOK || altBody["proxied"] != true {
		t.Fatalf("hybrid alternate-output fallback failed: %d %v", altResp.StatusCode, altBody)
	}

	if hits.Load() != 3 {
		t.Fatalf("expected 3 upstream proxy hits in hybrid mode, got %d", hits.Load())
	}
}
