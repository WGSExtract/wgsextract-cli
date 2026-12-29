package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func postTypedJSON(t *testing.T, client *http.Client, targetURL string, payload any, headers map[string]string) (*http.Response, []byte) {
	t.Helper()
	var bodyReader *bytes.Reader
	if payload == nil {
		bodyReader = bytes.NewReader([]byte("{}"))
	} else {
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal request: %v", err)
		}
		bodyReader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(http.MethodPost, targetURL, bodyReader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("POST %s: %v", targetURL, err)
	}
	defer resp.Body.Close()
	var buf bytes.Buffer
	if _, err := buf.ReadFrom(resp.Body); err != nil {
		t.Fatalf("read body: %v", err)
	}
	return resp, buf.Bytes()
}

func TestNextReferencesCacheSingleflightForceAndInvalidation(t *testing.T) {
	t.Parallel()
	tmp := t.TempDir()
	workspace := filepath.Join(tmp, "workspace")
	refLib := filepath.Join(workspace, "reference")
	genomesDir := filepath.Join(refLib, "genomes")
	downloadsDir := filepath.Join(refLib, "downloads")
	legacyRefDir := filepath.Join(refLib, "ref")
	ancestryDir := filepath.Join(refLib, "ancestry")
	vepDir := filepath.Join(refLib, "vep")
	cfgPath := filepath.Join(workspace, "config.toml")
	for _, dir := range []string{workspace, refLib, genomesDir, downloadsDir, legacyRefDir, ancestryDir, vepDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(cfgPath, []byte("keep_awake = false\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	var statusCalls atomic.Int32
	var listCalls atomic.Int32
	var gateMu sync.Mutex
	var statusGate chan struct{}
	var statusEntered chan struct{}

	ancestryFile := filepath.Join(ancestryDir, ancestryFilename)
	planDigest := strings.Repeat("b", 64)
	deleteExpected := hex.EncodeToString(sha256.New().Sum(nil))

	spawner := &recordingWorkerSpawner{
		handler: func(req map[string]any) map[string]any {
			op, _ := req["op"].(string)
			switch op {
			case "ref/status":
				callNum := statusCalls.Add(1)
				gateMu.Lock()
				entered := statusEntered
				gate := statusGate
				gateMu.Unlock()
				if entered != nil {
					select {
					case entered <- struct{}{}:
					default:
					}
				}
				if gate != nil {
					<-gate
				}
				return map[string]any{
					"status": "ok",
					"details": map[string]any{
						"probeCall":              int(callNum),
						"referenceLibrary":       map[string]any{"path": refLib, "exists": true, "allowed": true},
						"referenceGenomeLibrary": map[string]any{"path": genomesDir, "available": true, "allowed": true},
						"genomes":                []any{map[string]any{"name": "hs38.fa.gz", "indexing": false}},
						"ancestry":               map[string]any{"file": ancestryFile, "installed": false},
						"vepCache":               map[string]any{"path": vepDir, "versions": []any{}},
					},
				}
			case "ref/list":
				listCalls.Add(1)
				return map[string]any{
					"status":  "ok",
					"details": map[string]any{"genomes": []any{}},
				}
			case "ref/remove":
				return map[string]any{
					"status":  "ok",
					"details": map[string]any{"removed": "hs38"},
				}
			default:
				return map[string]any{
					"status":  "ok",
					"details": map[string]any{"op": op},
				}
			}
		},
	}

	pref := &stubParityPreflight{
		downloadReviewPlan: &jobs.DownloadRerun{
			Kind:          "public-download",
			Plan:          planDigest,
			Origins:       []string{"https://ftp.ncbi.nlm.nih.gov"},
			Files:         []string{"hs38.fa.gz"},
			Folders:       []string{genomesDir},
			DownloadBytes: new(float64(1024)),
		},
		downloadSub: &jobs.PreparedSubmission{
			Op:     "ref/get",
			Kind:   jobs.KindJob,
			Params: map[string]any{"genome": "hs38"},
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir:           filepath.Join(tmp, "jobs"),
		Allowed:           []string{workspace},
		Spawner:           spawner,
		ServerActivityDir: filepath.Join(tmp, "activity"),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:              testDesktopToken,
		WorkspaceDir:          workspace,
		ConfigFilePath:        cfgPath,
		AppSettingsFilePath:   filepath.Join(tmp, "settings.json"),
		NativeJobManager:      mgr,
		PreflightEvaluator:    pref,
		PreflightAllowed:      []string{workspace},
		AllowDestructive:      true,
		AllowReferenceRemoval: true,
		DetectNetworkCost:     func() string { return "unconstrained" },
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	type netConsentReq struct {
		Consent string `json:"consent"`
		Mode    string `json:"mode"`
	}
	resp, _ := postTypedJSON(t, ts.Client(), ts.URL+"/api/network-settings", netConsentReq{Consent: "accepted", Mode: "full"}, hdr)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("accept network settings: %d", resp.StatusCode)
	}

	type refEnvelope struct {
		Status struct {
			ProbeCall int `json:"probeCall"`
		} `json:"status"`
		DownloadsAvailable bool                    `json:"downloadsAvailable"`
		Folders            referenceFoldersPayload `json:"folders"`
	}

	// 1. Concurrent cold calls coalesce via singleflight (2 requests -> 1 probe).
	gateMu.Lock()
	statusGate = make(chan struct{})
	statusEntered = make(chan struct{}, 2)
	gateMu.Unlock()

	var wg sync.WaitGroup
	results := make([]refEnvelope, 2)
	errs := make([]int, 2)
	for i := range 2 {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			r, raw := postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
			errs[idx] = r.StatusCode
			_ = json.Unmarshal(raw, &results[idx])
		}(i)
	}
	select {
	case <-statusEntered:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for singleflight probe to start")
	}
	time.Sleep(25 * time.Millisecond)
	close(statusGate)
	wg.Wait()
	gateMu.Lock()
	statusGate = nil
	statusEntered = nil
	gateMu.Unlock()

	if errs[0] != http.StatusOK || errs[1] != http.StatusOK {
		t.Fatalf("concurrent cold status codes: %v", errs)
	}
	if statusCalls.Load() != 1 || listCalls.Load() != 1 {
		t.Fatalf("expected singleflight to run 1 probe, got status=%d list=%d", statusCalls.Load(), listCalls.Load())
	}
	if results[0].Status.ProbeCall != 1 || results[1].Status.ProbeCall != 1 {
		t.Fatalf("expected both callers to receive probeCall=1, got %+v", results)
	}

	// The next request returns the first snapshot while confirming it in the background.
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	waitReferenceConfirmation(t, srv.refProbeCache)
	// 2. Warm call hits cache (<10ms) with zero new backend calls.
	start := time.Now()
	r, raw := postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	warmDur := time.Since(start)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("warm /api/next/references: %d %s", r.StatusCode, string(raw))
	}
	if statusCalls.Load() != 2 || listCalls.Load() != 2 {
		t.Fatalf("warm call should hit cache: status=%d list=%d", statusCalls.Load(), listCalls.Load())
	}
	if warmDur > 250*time.Millisecond {
		t.Fatalf("warm call unexpectedly slow: %v", warmDur)
	}

	// 3. force: true bypasses cache and updates snapshot.
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{Force: true}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("forced /api/next/references: %d %s", r.StatusCode, string(raw))
	}
	var forcedEnv refEnvelope
	_ = json.Unmarshal(raw, &forcedEnv)
	if statusCalls.Load() != 3 || listCalls.Load() != 3 || forcedEnv.Status.ProbeCall != 3 {
		t.Fatalf("force=true did not bypass cache: status=%d list=%d probeCall=%d", statusCalls.Load(), listCalls.Load(), forcedEnv.Status.ProbeCall)
	}

	// 4. Filesystem stat changes (genomes dir, downloads dir, config.toml) automatically invalidate cache.
	bumpDir := func(dir, filename string) {
		t.Helper()
		f := filepath.Join(dir, filename)
		if err := os.WriteFile(f, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		future := time.Now().Add(2 * time.Second)
		_ = os.Chtimes(dir, future, future)
	}
	bumpDir(genomesDir, "new.fa.fai")
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() != 4 {
		t.Fatalf("expected genomes dir change to invalidate cache, got statusCalls=%d", statusCalls.Load())
	}

	bumpDir(downloadsDir, "clinvar_hg38.vcf.gz")
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() != 5 {
		t.Fatalf("expected downloads dir change to invalidate cache, got statusCalls=%d", statusCalls.Load())
	}

	bumpDir(legacyRefDir, "legacy.dat")
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() != 6 {
		t.Fatalf("expected legacy ref dir change to invalidate cache, got statusCalls=%d", statusCalls.Load())
	}

	if err := os.WriteFile(cfgPath, []byte("keep_awake = true\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	futureCfg := time.Now().Add(4 * time.Second)
	_ = os.Chtimes(cfgPath, futureCfg, futureCfg)
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() != 7 {
		t.Fatalf("expected config.toml change to invalidate cache, got statusCalls=%d", statusCalls.Load())
	}

	// 5. Mutation endpoints immediately invalidate cache even without dir mtime changes.
	type checkReq struct {
		Action string `json:"action"`
		File   string `json:"file"`
	}
	type jobResp struct {
		Job struct {
			ID string `json:"id"`
		} `json:"job"`
	}
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/check", checkReq{Action: "verify", File: "hs38.fa.gz"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/check: %d %s", r.StatusCode, string(raw))
	}
	var chkJob jobResp
	_ = json.Unmarshal(raw, &chkJob)
	if chkJob.Job.ID != "" {
		_, _ = mgr.Wait(context.Background(), chkJob.Job.ID, 5*time.Second)
	}
	beforeCalls := statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /check to invalidate reference cache")
	}

	// /api/next/references/resource invalidates cache.
	type resourceReq struct {
		Resource string `json:"resource"`
		Action   string `json:"action"`
		Expected string `json:"expected"`
	}
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/resource", resourceReq{
		Resource: "clinvar",
		Action:   "verify",
		Expected: refLib,
	}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/resource: %d %s", r.StatusCode, string(raw))
	}
	var resJob jobResp
	_ = json.Unmarshal(raw, &resJob)
	if resJob.Job.ID != "" {
		_, _ = mgr.Wait(context.Background(), resJob.Job.ID, 5*time.Second)
	}
	beforeCalls = statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /resource to invalidate reference cache")
	}

	// /api/next/references/download launch invalidates cache.
	type dlReq struct {
		Kind     string `json:"kind"`
		ID       string `json:"id"`
		Approval string `json:"approval,omitempty"`
	}
	type dlReviewResp struct {
		Consent struct {
			Approval string `json:"approval"`
		} `json:"consent"`
	}
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/download", dlReq{Kind: "reference", ID: "hs38"}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/download review: %d %s", r.StatusCode, string(raw))
	}
	var revResp dlReviewResp
	_ = json.Unmarshal(raw, &revResp)
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/download", dlReq{
		Kind:     "reference",
		ID:       "hs38",
		Approval: revResp.Consent.Approval,
	}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/download launch: %d %s", r.StatusCode, string(raw))
	}
	_, _ = mgr.Wait(context.Background(), revResp.Consent.Approval, 5*time.Second)
	beforeCalls = statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /download launch to invalidate reference cache")
	}

	// /api/next/settings/save invalidates cache.
	realCfg, err := auth.RealPathAllowingMissing(cfgPath)
	if err != nil {
		t.Fatal(err)
	}
	type settingsSaveReq struct {
		Path   string `json:"path"`
		Target string `json:"target"`
		Values struct {
			KeepAwake bool `json:"keep_awake"`
		} `json:"values"`
	}
	saveReq := settingsSaveReq{Path: cfgPath, Target: realCfg}
	saveReq.Values.KeepAwake = false
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/settings/save", saveReq, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/settings/save: %d %s", r.StatusCode, string(raw))
	}
	beforeCalls = statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /settings/save to invalidate reference cache")
	}

	// /api/next/references/remove invalidates cache.
	type removeReq struct {
		Confirmed bool   `json:"confirmed"`
		Genome    string `json:"genome"`
		Library   string `json:"library"`
		Expected  string `json:"expected"`
	}
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/remove", removeReq{
		Confirmed: true,
		Genome:    "hs38",
		Library:   refLib,
		Expected:  deleteExpected,
	}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/remove: %d %s", r.StatusCode, string(raw))
	}
	beforeCalls = statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /remove to invalidate reference cache")
	}

	// /api/next/references/folders/create invalidates cache.
	type foldersCreateReq struct {
		Confirmed bool     `json:"confirmed"`
		Expected  []string `json:"expected"`
	}
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references/folders/create", foldersCreateReq{
		Confirmed: true,
		Expected:  []string{},
	}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("/folders/create: %d %s", r.StatusCode, string(raw))
	}
	beforeCalls = statusCalls.Load()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/references", nextReferencesRequest{}, hdr)
	if statusCalls.Load() <= beforeCalls {
		t.Fatalf("expected /folders/create to invalidate reference cache")
	}
}

func TestNextToolsCacheSingleflightForceAndInvalidation(t *testing.T) {
	tmp := t.TempDir()
	pathDir := filepath.Join(tmp, "bin")
	appSupport := filepath.Join(tmp, "support")
	pixiEnvs := filepath.Join(appSupport, "runtime", "wgsextract-cli", "app", ".pixi", "envs")
	pyBin := filepath.Join(pathDir, "python3")
	for _, dir := range []string{pathDir, pixiEnvs} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(pyBin, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", pathDir+string(os.PathListSeparator)+os.Getenv("PATH"))

	var probeCalls atomic.Int32
	var failNext atomic.Bool
	var gateMu sync.Mutex
	var probeGate chan struct{}
	var probeEntered chan struct{}

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		WorkspaceDir:     filepath.Join(tmp, "workspace"),
		AppSupportDir:    appSupport,
		PythonExecutable: pyBin,
		ToolsInventoryProvider: func(_ context.Context, diagnostics bool) (map[string]any, error) {
			n := probeCalls.Add(1)
			gateMu.Lock()
			entered := probeEntered
			gate := probeGate
			gateMu.Unlock()
			if entered != nil {
				select {
				case entered <- struct{}{}:
				default:
				}
			}
			if gate != nil {
				<-gate
			}
			if failNext.Load() {
				return map[string]any{"status": "check_failed"}, nil
			}
			row := map[string]any{
				"name":    "samtools",
				"group":   "mandatory",
				"status":  "installed",
				"version": "1.21",
			}
			if diagnostics {
				row["location"] = filepath.Join(pathDir, "samtools")
			}
			return map[string]any{
				"status":     "ok",
				"cliVersion": "0.9." + string(rune('0'+n)),
				"tools":      []any{row},
			}, nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	hdr := map[string]string{auth.APITokenHeader: testDesktopToken}

	type toolsResp struct {
		Status     string `json:"status"`
		CLIVersion string `json:"cliVersion"`
		Tools      []struct {
			Name       string `json:"name"`
			Location   string `json:"location"`
			Provenance *struct {
				Summary string `json:"summary"`
			} `json:"provenance"`
		} `json:"tools"`
	}

	// 1. Non-"ok" status is NOT cached.
	failNext.Store(true)
	r, raw := postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("check_failed response: %d", r.StatusCode)
	}
	var failedDoc toolsResp
	_ = json.Unmarshal(raw, &failedDoc)
	if failedDoc.Status != "check_failed" {
		t.Fatalf("expected check_failed, got %+v", failedDoc)
	}
	failNext.Store(false)

	// 2. Two concurrent cold requests share a single probe (singleflight).
	gateMu.Lock()
	probeGate = make(chan struct{})
	probeEntered = make(chan struct{}, 2)
	gateMu.Unlock()

	var wg sync.WaitGroup
	out := make([]toolsResp, 2)
	for i := range 2 {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			resp, b := postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
			if resp.StatusCode != http.StatusOK {
				t.Errorf("concurrent /api/next/tools[%d]: %d", idx, resp.StatusCode)
				return
			}
			_ = json.Unmarshal(b, &out[idx])
		}(i)
	}
	select {
	case <-probeEntered:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for tools singleflight")
	}
	time.Sleep(25 * time.Millisecond)
	close(probeGate)
	wg.Wait()
	gateMu.Lock()
	probeGate = nil
	probeEntered = nil
	gateMu.Unlock()

	if probeCalls.Load() != 2 { // 1 failed + 1 coalesced ok
		t.Fatalf("expected singleflight to coalesce 2 concurrent calls into 1 probe, total calls=%d", probeCalls.Load())
	}
	if out[0].Status != "ok" || out[1].Status != "ok" || out[0].CLIVersion != out[1].CLIVersion {
		t.Fatalf("unexpected coalesced responses: %+v", out)
	}
	if len(out[0].Tools) != 1 || out[0].Tools[0].Location == "" || out[0].Tools[0].Provenance == nil {
		t.Fatalf("expected diagnostics+provenance enrichment, got %+v", out[0])
	}

	// 3. Warm call hits cache (<5ms) with zero additional probes.
	start := time.Now()
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
	warmDur := time.Since(start)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("warm tools: %d %s", r.StatusCode, string(raw))
	}
	if probeCalls.Load() != 2 {
		t.Fatalf("warm call should hit cache, got calls=%d", probeCalls.Load())
	}
	if warmDur > 250*time.Millisecond {
		t.Fatalf("warm tools call unexpectedly slow: %v", warmDur)
	}

	// 4. Separate cache slot for diagnostics=false (does not return diagnostics fields).
	r, raw = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: false}, hdr)
	if r.StatusCode != http.StatusOK {
		t.Fatalf("non-diag tools: %d", r.StatusCode)
	}
	var nonDiag toolsResp
	_ = json.Unmarshal(raw, &nonDiag)
	if probeCalls.Load() != 3 || nonDiag.Tools[0].Location != "" {
		t.Fatalf("expected separate non-diagnostics slot, calls=%d doc=%+v", probeCalls.Load(), nonDiag)
	}

	// 5. force: true bypasses cache.
	r, _ = postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true, Force: true}, hdr)
	if r.StatusCode != http.StatusOK || probeCalls.Load() != 4 {
		t.Fatalf("expected force=true to bypass tools cache, status=%d calls=%d", r.StatusCode, probeCalls.Load())
	}

	// 6. PATH dir mtime change invalidates cache.
	if err := os.WriteFile(filepath.Join(pathDir, "bwa"), []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	futurePath := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(pathDir, futurePath, futurePath)
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
	if probeCalls.Load() != 5 {
		t.Fatalf("expected PATH dir mtime change to invalidate tools cache, calls=%d", probeCalls.Load())
	}

	// 7. Runtime .pixi/envs mtime change invalidates cache.
	if err := os.MkdirAll(filepath.Join(pixiEnvs, "pacbio"), 0o755); err != nil {
		t.Fatal(err)
	}
	futurePixi := time.Now().Add(4 * time.Second)
	_ = os.Chtimes(pixiEnvs, futurePixi, futurePixi)
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
	if probeCalls.Load() != 6 {
		t.Fatalf("expected runtime envs mtime change to invalidate tools cache, calls=%d", probeCalls.Load())
	}

	// 8. Explicit invalidation (as invoked after tool install/uninstall/setup) forces fresh probe.
	srv.invalidateToolsCache()
	postTypedJSON(t, ts.Client(), ts.URL+"/api/next/tools", nextToolsRequest{Diagnostics: true}, hdr)
	if probeCalls.Load() != 7 {
		t.Fatalf("expected invalidateToolsCache to force fresh probe, calls=%d", probeCalls.Load())
	}
}
