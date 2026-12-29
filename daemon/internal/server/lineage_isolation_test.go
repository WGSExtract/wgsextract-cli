package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestNeedsPreGeneratedJobIDForIsolatedOpsAndSurfaces(t *testing.T) {
	t.Parallel()

	isolatedOps := []string{
		"lineage/y",
		"lineage/mt",
		"lineage/y-str",
		"ancestry/admixture",
		"ancestry/relate",
		"report/hirisplex-s",
		"microarray/identify",
	}
	origins := []*jobs.JobOrigin{
		nil,
		{Surface: "api"},
		{Surface: "tools"},
		{Surface: "person", People: []string{"Byron"}},
		{Surface: "guided"},
		{Surface: "batch"},
	}
	for _, op := range isolatedOps {
		for _, origin := range origins {
			if !jobs.NeedsPreGeneratedJobID(op, origin) {
				t.Fatalf("expected NeedsPreGeneratedJobID(%q, %+v) = true", op, origin)
			}
		}
	}

	if !jobs.NeedsPreGeneratedJobID("reads/convert", &jobs.JobOrigin{Surface: "person"}) {
		t.Fatal("expected person surface to pre-generate job ID")
	}
	if !jobs.NeedsPreGeneratedJobID("reads/convert", &jobs.JobOrigin{Surface: "guided"}) {
		t.Fatal("expected guided surface to pre-generate job ID")
	}
	if jobs.NeedsPreGeneratedJobID("sign/create", &jobs.JobOrigin{Surface: "api"}) {
		t.Fatal("expected sign/create on api surface not to force pre-generated job ID")
	}
	if jobs.NeedsPreGeneratedJobID("qc/coverage", &jobs.JobOrigin{Surface: "tools"}) {
		t.Fatal("expected qc/coverage on tools surface not to force pre-generated job ID")
	}
}

func TestGenerateUUIDv4MatchesRequireUUIDv4(t *testing.T) {
	t.Parallel()

	seen := make(map[string]struct{}, 16)
	for i := 0; i < 16; i++ {
		id, err := jobs.GenerateUUIDv4()
		if err != nil {
			t.Fatalf("GenerateUUIDv4() error: %v", err)
		}
		if err := jobs.RequireUUIDv4(id); err != nil {
			t.Fatalf("GenerateUUIDv4() returned invalid UUIDv4 %q: %v", id, err)
		}
		if _, dup := seen[id]; dup {
			t.Fatalf("duplicate UUIDv4 generated: %q", id)
		}
		seen[id] = struct{}{}
	}
}

type stubIsolationPreflight struct {
	stubParityPreflight
	outRoot             string
	mu                  sync.Mutex
	estimateJobIDs      []string
	publicDownloadIDs   []string
	prepareRerunJobIDs  []string
	prepareRerunResumes []bool
}

func (s *stubIsolationPreflight) root() string {
	if s.outRoot != "" {
		return s.outRoot
	}
	return "/out"
}

func (s *stubIsolationPreflight) Estimate(_ context.Context, req jobs.EstimateRequest) (map[string]any, error) {
	s.mu.Lock()
	s.estimateJobIDs = append(s.estimateJobIDs, req.JobID)
	s.mu.Unlock()
	return map[string]any{
		"ready":  true,
		"params": map[string]any{"input": req.Params["input"], "outdir": filepath.Join(s.root(), "ancestry-"+req.JobID)},
	}, nil
}

func (s *stubIsolationPreflight) PreparePublicDownload(_ context.Context, body map[string]any, jobID string, _ jobs.PreflightContext) (*jobs.PublicDownloadResult, error) {
	s.mu.Lock()
	s.publicDownloadIDs = append(s.publicDownloadIDs, jobID)
	s.mu.Unlock()
	plan := map[string]any{
		"plan":           strings.Repeat("a", 64),
		"origins":        []string{"https://example.org"},
		"files":          []string{"tree.zip"},
		"folders":        []string{"/ref"},
		"download_bytes": 123,
	}
	if _, hasPlan := body["plan"]; !hasPlan {
		return &jobs.PublicDownloadResult{Review: true, Plan: plan}, nil
	}
	outdir := filepath.Join(s.root(), "ancestry-"+jobID)
	return &jobs.PublicDownloadResult{
		Review: false,
		Plan:   plan,
		Submission: &jobs.PreparedSubmission{
			Op:             "lineage/mt",
			Kind:           jobs.KindJob,
			Params:         map[string]any{"input": filepath.Join(s.root(), "sample.vcf.gz"), "outdir": outdir},
			Outdir:         outdir,
			IsolatedOutdir: true,
			WriteFolders:   []string{outdir},
		},
	}, nil
}

func (s *stubIsolationPreflight) DescribeRerun(_ context.Context, _ jobs.RerunPlanRequest) (map[string]any, error) {
	return map[string]any{"kind": "offline"}, nil
}

func (s *stubIsolationPreflight) PrepareRerun(_ context.Context, req jobs.PrepareRerunRequest) (*jobs.PreparedSubmission, error) {
	s.mu.Lock()
	s.prepareRerunJobIDs = append(s.prepareRerunJobIDs, req.JobID)
	s.prepareRerunResumes = append(s.prepareRerunResumes, req.Resume)
	s.mu.Unlock()
	wasIsolated, _ := req.Job["isolated_outdir"].(bool)
	savedOutdir := ""
	if params, ok := req.Job["params"].(map[string]any); ok {
		savedOutdir, _ = params["outdir"].(string)
	}
	outdir := savedOutdir
	if outdir == "" {
		outdir = filepath.Join(s.root(), "ancestry-orig")
	}
	if !req.Resume && wasIsolated && req.JobID != "" {
		outdir = filepath.Join(s.root(), "ancestry-"+req.JobID)
	}
	return &jobs.PreparedSubmission{
		Op:             "lineage/y",
		Kind:           jobs.KindJob,
		Params:         map[string]any{"input": filepath.Join(s.root(), "byron.vcf.gz"), "outdir": outdir},
		Outdir:         outdir,
		IsolatedOutdir: wasIsolated,
		WriteFolders:   []string{outdir},
	}, nil
}

func (s *stubIsolationPreflight) PrepareAnalysisBatch(_ context.Context, _ map[string]any, _ bool, _ string, _ jobs.PreflightContext) (*jobs.PreparedAnalysisBatch, error) {
	return nil, &jobs.RequestError{Status: http.StatusNotImplemented, Code: "not_implemented", Message: "stub"}
}

func (s *stubIsolationPreflight) JobCoverage(_ context.Context, _ jobs.JobCoverageRequest) (*jobs.CoverageOutcome, error) {
	return nil, &jobs.RequestError{Status: http.StatusNotImplemented, Code: "not_implemented", Message: "stub"}
}

func (s *stubIsolationPreflight) PrepareAlternateOutput(_ context.Context, _ jobs.AlternateOutputRequest) (*jobs.AlternateOutputResult, error) {
	return nil, &jobs.RequestError{Status: http.StatusNotImplemented, Code: "not_implemented", Message: "stub"}
}

func TestHeaderlessEstimatePreGeneratesUUIDv4ForIsolatedOps(t *testing.T) {
	t.Parallel()

	stub := &stubIsolationPreflight{}
	srv := &Server{
		cfg:       Config{CLIOnly: true, MaxBodyBytes: defaultMaxJSONBodyBytes},
		preflight: stub,
	}
	ws := buildTestWorkspaceLease(t).mustSnapshot()

	req := httptest.NewRequest(http.MethodPost, "/v1/estimate", strings.NewReader(`{"op":"lineage/y","params":{"input":"/in/byron.vcf.gz"}}`))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()

	srv.handleNativeV1Estimate(rec, req, ws, stub)
	if rec.Code != http.StatusOK {
		t.Fatalf("estimate failed: %d %s", rec.Code, rec.Body.String())
	}
	stub.mu.Lock()
	ids := append([]string(nil), stub.estimateJobIDs...)
	stub.mu.Unlock()
	if len(ids) != 1 {
		t.Fatalf("expected 1 estimate call, got %d", len(ids))
	}
	if err := jobs.RequireUUIDv4(ids[0]); err != nil {
		t.Fatalf("expected pre-generated UUIDv4 in headerless /v1/estimate, got %q: %v", ids[0], err)
	}

	// Non-isolated op on api surface keeps JobID empty.
	req2 := httptest.NewRequest(http.MethodPost, "/v1/estimate", strings.NewReader(`{"op":"sign/create","params":{"paths":["/in/a.txt"]}}`))
	req2.Header.Set("Content-Type", "application/json")
	rec2 := httptest.NewRecorder()
	srv.handleNativeV1Estimate(rec2, req2, ws, stub)
	if rec2.Code != http.StatusOK {
		t.Fatalf("sign/create estimate failed: %d %s", rec2.Code, rec2.Body.String())
	}
	stub.mu.Lock()
	secondID := stub.estimateJobIDs[1]
	stub.mu.Unlock()
	if secondID != "" {
		t.Fatalf("expected empty JobID for non-isolated sign/create estimate, got %q", secondID)
	}
}

func TestLaunchPublicDownloadPassesJobIDToPreparePublicDownload(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	outRoot := filepath.Join(tmp, "out")
	if err := os.MkdirAll(outRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	stub := &stubIsolationPreflight{outRoot: outRoot}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{tmp},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv := &Server{
		cfg:       Config{MaxBodyBytes: defaultMaxJSONBodyBytes},
		preflight: stub,
	}
	srv.workspace = newWorkspaceGeneration(t.Context(), workspaceSnapshot{
		generation:    1,
		nativeJobs:    mgr,
		admissionGate: make(chan struct{}, 1),
	})
	ws := testWorkspaceLease(t, srv.workspace).mustSnapshot()

	launchID1 := "11111111-1111-4111-8111-111111111111"
	launchID2 := "22222222-2222-4222-8222-222222222222"
	for _, jid := range []string{launchID1, launchID2} {
		gotID, herr := srv.launchPublicDownload(
			context.Background(),
			ws,
			refServerCaps{native: true},
			map[string]any{
				"kind":                 "analysis",
				"id":                   "lineage/mt",
				"plan":                 strings.Repeat("a", 64),
				"network":              "low",
				"allow_large_download": false,
				"options":              map[string]any{"input": filepath.Join(tmp, "sample.vcf.gz")},
			},
			jid,
			"",
		)
		if herr != nil {
			t.Fatalf("launchPublicDownload(%s) failed: %+v", jid, herr)
		}
		if gotID != jid {
			t.Fatalf("expected job ID %q, got %q", jid, gotID)
		}
	}

	stub.mu.Lock()
	gotIDs := append([]string(nil), stub.publicDownloadIDs...)
	stub.mu.Unlock()
	if len(gotIDs) != 2 || gotIDs[0] != launchID1 || gotIDs[1] != launchID2 {
		t.Fatalf("expected PreparePublicDownload to receive [%s, %s], got %v", launchID1, launchID2, gotIDs)
	}
	// Verify review still sends empty jobID.
	if _, herr := srv.reviewPublicDownloadPlan(context.Background(), ws, refServerCaps{native: true}, map[string]any{
		"kind": "analysis",
		"id":   "lineage/mt",
	}); herr != nil {
		t.Fatalf("reviewPublicDownloadPlan failed: %+v", herr)
	}
	stub.mu.Lock()
	reviewID := stub.publicDownloadIDs[2]
	stub.mu.Unlock()
	if reviewID != "" {
		t.Fatalf("expected review PreparePublicDownload jobID to be empty, got %q", reviewID)
	}
}

func TestDispatchNativeRerunAllocatesFreshUUIDv4UnlessResuming(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	outRoot := filepath.Join(tmp, "out")
	if err := os.MkdirAll(outRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	stub := &stubIsolationPreflight{outRoot: outRoot}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{tmp},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	origID := "aaaaaaaa-1111-4111-8111-111111111111"
	origOutdir := filepath.Join(outRoot, "ancestry-"+origID)
	if err := os.MkdirAll(origOutdir, 0o755); err != nil {
		t.Fatal(err)
	}
	origSnap, err := mgr.Submit(jobs.SubmitRequest{
		ID:             origID,
		Op:             "lineage/y",
		Kind:           jobs.KindJob,
		Params:         map[string]any{"input": filepath.Join(tmp, "byron.vcf.gz"), "outdir": origOutdir},
		IsolatedOutdir: true,
		Origin:         &jobs.JobOrigin{Surface: "person", People: []string{"Byron"}},
	})
	if err != nil {
		t.Fatalf("Submit orig: %v", err)
	}
	if !origSnap.IsolatedOutdir() {
		t.Fatal("expected origSnap.IsolatedOutdir() == true")
	}
	origJobMap := snapshotToPreflightJobMap(origSnap)
	if iso, _ := origJobMap["isolated_outdir"].(bool); !iso {
		t.Fatalf("expected snapshotToPreflightJobMap to propagate isolated_outdir=true, got %+v", origJobMap)
	}

	srv := &Server{
		cfg:       Config{MaxBodyBytes: defaultMaxJSONBodyBytes},
		preflight: stub,
	}
	srv.workspace = newWorkspaceGeneration(t.Context(), workspaceSnapshot{
		generation:    1,
		nativeJobs:    mgr,
		admissionGate: make(chan struct{}, 1),
	})
	ws := testWorkspaceLease(t, srv.workspace).mustSnapshot()

	// 1. Fresh rerun (Resume: false) pre-generates a fresh UUIDv4, submits with that exact ID,
	//    and persists IsolatedOutdir=true on the rerun record.
	recFresh := httptest.NewRecorder()
	reqFresh := httptest.NewRequest(http.MethodPost, "/v1/jobs/"+origID+"/rerun", nil)
	srv.dispatchNativeRerun(recFresh, reqFresh, context.Background(), ws, origSnap, origJobMap, stub, jobs.PrepareRerunRequest{
		Job:     origJobMap,
		Resume:  false,
		Offline: true,
		Context: jobs.PreflightContext{Allowed: []string{tmp}, DefaultOutdir: outRoot},
	}, true)
	if recFresh.Code != http.StatusAccepted {
		t.Fatalf("fresh rerun failed: %d %s", recFresh.Code, recFresh.Body.String())
	}
	var freshResp struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(recFresh.Body.Bytes(), &freshResp); err != nil {
		t.Fatal(err)
	}
	stub.mu.Lock()
	prepFreshID := stub.prepareRerunJobIDs[0]
	stub.mu.Unlock()
	if err := jobs.RequireUUIDv4(prepFreshID); err != nil {
		t.Fatalf("expected valid UUIDv4 for fresh rerun PrepareRerun, got %q: %v", prepFreshID, err)
	}
	if freshResp.ID != prepFreshID || freshResp.ID == origID {
		t.Fatalf("expected submitted fresh rerun ID %q to match prepared %q and differ from %q", freshResp.ID, prepFreshID, origID)
	}
	freshSnap, err := mgr.Get(freshResp.ID)
	if err != nil || !freshSnap.IsolatedOutdir() {
		t.Fatalf("expected fresh rerun snapshot to persist IsolatedOutdir=true, got snap=%v err=%v", freshSnap, err)
	}

	// 2. Step-resume (Resume: true) leaves req.JobID empty so original outdir is kept,
	//    AND carries IsolatedOutdir=true forward onto the resumed record so a later fresh rerun isolates!
	recResume := httptest.NewRecorder()
	reqResume := httptest.NewRequest(http.MethodPost, "/v1/jobs/"+origID+"/rerun?resume=1", nil)
	srv.dispatchNativeRerun(recResume, reqResume, context.Background(), ws, origSnap, origJobMap, stub, jobs.PrepareRerunRequest{
		Job:     origJobMap,
		Resume:  true,
		Offline: true,
		Context: jobs.PreflightContext{Allowed: []string{tmp}, DefaultOutdir: outRoot},
	}, true)
	if recResume.Code != http.StatusAccepted {
		t.Fatalf("resume rerun failed: %d %s", recResume.Code, recResume.Body.String())
	}
	var resumeResp struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(recResume.Body.Bytes(), &resumeResp); err != nil {
		t.Fatal(err)
	}
	stub.mu.Lock()
	prepResumeID := stub.prepareRerunJobIDs[1]
	stub.mu.Unlock()
	if prepResumeID != "" {
		t.Fatalf("expected empty JobID on step-resume PrepareRerun, got %q", prepResumeID)
	}
	resumedSnap, err := mgr.Get(resumeResp.ID)
	if err != nil || !resumedSnap.IsolatedOutdir() {
		t.Fatalf("expected resumed snapshot to carry IsolatedOutdir=true, got snap=%v err=%v", resumedSnap, err)
	}
	resumedOutdir, _ := resumedSnap.Params()["outdir"].(string)
	if resumedOutdir != origOutdir {
		t.Fatalf("expected step-resume to reuse original isolated outdir %q, got %q", origOutdir, resumedOutdir)
	}

	// 3. Fresh rerun of the step-resumed snapshot allocates a NEW isolated directory (not origOutdir).
	resumedJobMap := snapshotToPreflightJobMap(resumedSnap)
	recFreshAfterResume := httptest.NewRecorder()
	reqFreshAfterResume := httptest.NewRequest(http.MethodPost, "/v1/jobs/"+resumedSnap.ID()+"/rerun", nil)
	srv.dispatchNativeRerun(recFreshAfterResume, reqFreshAfterResume, context.Background(), ws, resumedSnap, resumedJobMap, stub, jobs.PrepareRerunRequest{
		Job:     resumedJobMap,
		Resume:  false,
		Offline: true,
		Context: jobs.PreflightContext{Allowed: []string{tmp}, DefaultOutdir: outRoot},
	}, true)
	if recFreshAfterResume.Code != http.StatusAccepted {
		t.Fatalf("fresh rerun after resume failed: %d %s", recFreshAfterResume.Code, recFreshAfterResume.Body.String())
	}
	var freshAfterResumeResp struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(recFreshAfterResume.Body.Bytes(), &freshAfterResumeResp); err != nil {
		t.Fatal(err)
	}
	freshAfterResumeSnap, err := mgr.Get(freshAfterResumeResp.ID)
	if err != nil || !freshAfterResumeSnap.IsolatedOutdir() {
		t.Fatalf("expected fresh-after-resume snapshot to carry IsolatedOutdir=true, got snap=%v err=%v", freshAfterResumeSnap, err)
	}
	freshAfterResumeOutdir, _ := freshAfterResumeSnap.Params()["outdir"].(string)
	wantFreshOutdir := filepath.Join(outRoot, "ancestry-"+freshAfterResumeResp.ID)
	if freshAfterResumeOutdir != wantFreshOutdir || freshAfterResumeOutdir == origOutdir {
		t.Fatalf("expected fresh rerun after resume to allocate new isolated outdir %q (distinct from %q), got %q", wantFreshOutdir, origOutdir, freshAfterResumeOutdir)
	}
}

func TestV1DownloadsRoutePassesEmptyIDOnReviewAndRequestUUIDOnLaunch(t *testing.T) {
	t.Parallel()

	tmp := t.TempDir()
	outRoot := filepath.Join(tmp, "out")
	if err := os.MkdirAll(outRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	stub := &stubIsolationPreflight{outRoot: outRoot}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{tmp},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv := &Server{
		cfg: Config{
			CLIOnly:              true,
			EffectiveNetworkMode: func() string { return "full" },
			MaxBodyBytes:         defaultMaxJSONBodyBytes,
		},
		preflight: stub,
	}
	srv.workspace = newWorkspaceGeneration(t.Context(), workspaceSnapshot{
		generation:    1,
		nativeJobs:    mgr,
		admissionGate: make(chan struct{}, 1),
	})
	ws := testWorkspaceLease(t, srv.workspace).mustSnapshot()

	// 1. Review via POST /v1/data/downloads passes empty jobID ("") to PreparePublicDownload.
	reviewPayload, err := json.Marshal(map[string]any{
		"kind":    "analysis",
		"id":      "lineage/mt",
		"options": map[string]any{"input": filepath.Join(tmp, "sample.vcf.gz")},
	})
	if err != nil {
		t.Fatal(err)
	}
	reviewReq := httptest.NewRequest(http.MethodPost, "/v1/data/downloads", strings.NewReader(string(reviewPayload)))
	reviewReq.Header.Set("Content-Type", "application/json")
	reviewRec := httptest.NewRecorder()
	srv.handleNativeV1Downloads(reviewRec, reviewReq, ws, mgr, stub)
	if reviewRec.Code != http.StatusOK {
		t.Fatalf("POST /v1/data/downloads review failed: %d %s", reviewRec.Code, reviewRec.Body.String())
	}
	var reviewResp struct {
		Plan string `json:"plan"`
	}
	if err := json.Unmarshal(reviewRec.Body.Bytes(), &reviewResp); err != nil {
		t.Fatal(err)
	}

	// 2. Consented launch via POST /v1/data/downloads passes the exact X-WGSE-Job-ID UUID to PreparePublicDownload.
	launchID := "44444444-4444-4444-8444-444444444444"
	launchPayload, _ := json.Marshal(map[string]any{
		"kind":                 "analysis",
		"id":                   "lineage/mt",
		"options":              map[string]any{"input": filepath.Join(tmp, "sample.vcf.gz")},
		"plan":                 reviewResp.Plan,
		"network":              "full",
		"allow_large_download": false,
	})
	launchReq := httptest.NewRequest(http.MethodPost, "/v1/data/downloads", strings.NewReader(string(launchPayload)))
	launchReq.Header.Set("Content-Type", "application/json")
	launchReq.Header.Set("X-WGSE-Job-ID", launchID)
	launchRec := httptest.NewRecorder()
	srv.handleNativeV1Downloads(launchRec, launchReq, ws, mgr, stub)
	if launchRec.Code != http.StatusAccepted {
		t.Fatalf("POST /v1/data/downloads launch failed: %d %s", launchRec.Code, launchRec.Body.String())
	}

	stub.mu.Lock()
	gotIDs := append([]string(nil), stub.publicDownloadIDs...)
	stub.mu.Unlock()
	if len(gotIDs) != 2 || gotIDs[0] != "" || gotIDs[1] != launchID {
		t.Fatalf("expected PreparePublicDownload IDs [\"\", %q], got %v", launchID, gotIDs)
	}
	admitted, err := mgr.Get(launchID)
	if err != nil || admitted == nil || !admitted.IsolatedOutdir() {
		t.Fatalf("expected admitted /v1/data/downloads job %q with IsolatedOutdir=true, got %v err=%v", launchID, admitted, err)
	}
}
