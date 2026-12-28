package server

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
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

func evalTestDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if resolved, err := filepath.EvalSymlinks(dir); err == nil {
		return resolved
	}
	return dir
}

func testWGSEFP1(t *testing.T, data []byte) string {
	t.Helper()
	h := sha256.New()
	_, _ = fmt.Fprintf(h, "wgse-fp1\x00%d\x00", len(data))
	h.Write(data)
	return "wgse-fp1:" + hex.EncodeToString(h.Sum(nil))
}

func buildMinimalBAMBytes(t *testing.T, samHeader string) []byte {
	t.Helper()
	var raw bytes.Buffer
	raw.WriteString("BAM\x01")
	_ = binary.Write(&raw, binary.LittleEndian, int32(len(samHeader)))
	raw.WriteString(samHeader)
	_ = binary.Write(&raw, binary.LittleEndian, int32(0)) // n_ref = 0

	var gzBuf bytes.Buffer
	gw := gzip.NewWriter(&gzBuf)
	if _, err := gw.Write(raw.Bytes()); err != nil {
		t.Fatal(err)
	}
	if err := gw.Close(); err != nil {
		t.Fatal(err)
	}
	return gzBuf.Bytes()
}

type lookupCapturePreflight struct {
	stubServerQueryPreflight
	mu             sync.Mutex
	lastAllowed    []string
	lastLookupName string
	lastLookupArgs map[string]any
	lastLookupCtx  jobs.PreflightContext
	lookupCalls    int
	runLookupFn    func(ctx context.Context, name string, args map[string]any, pctx jobs.PreflightContext) (jobs.LookupResult, error)
}

func (p *lookupCapturePreflight) ListLookups(_ context.Context, _ jobs.PreflightContext) ([]jobs.LookupSpec, error) {
	return []jobs.LookupSpec{}, nil
}

func (p *lookupCapturePreflight) RunLookup(ctx context.Context, name string, args map[string]any, pctx jobs.PreflightContext) (jobs.LookupResult, error) {
	p.mu.Lock()
	p.lookupCalls++
	p.lastLookupName = name
	p.lastLookupArgs = args
	p.lastLookupCtx = pctx.Clone()
	fn := p.runLookupFn
	p.mu.Unlock()
	if fn != nil {
		return fn(ctx, name, args, pctx)
	}
	return jobs.LookupDocument{}, nil
}

func (p *lookupCapturePreflight) ListWorkingCopies(_ context.Context, pctx jobs.PreflightContext) (*jobs.WorkingCopies, error) {
	p.mu.Lock()
	p.lastAllowed = append([]string(nil), pctx.Allowed...)
	p.mu.Unlock()
	return &jobs.WorkingCopies{Mode: "auto", IdleHours: 24, MaxSizeGib: 250, Copies: []jobs.WorkingCopyView{}}, nil
}

func (p *lookupCapturePreflight) RemoveWorkingCopy(_ context.Context, id string, pctx jobs.PreflightContext) (*jobs.WorkingCopyRemoved, error) {
	p.mu.Lock()
	p.lastAllowed = append([]string(nil), pctx.Allowed...)
	p.removedID = id
	p.mu.Unlock()
	return &jobs.WorkingCopyRemoved{Removed: true}, nil
}

// Finding 1 (P0): Remote library file downloads must fail closed when a person's catalog
// or the library registry becomes unreadable after the file ID was previously visible.
func TestRemoteLibraryDownloadFailsClosedWhenCatalogOrRegistryUnreadable(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	personDir := filepath.Join(allowedDir, "Alice")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	vcfPath := filepath.Join(personDir, "alice.vcf")
	vcfContent := "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
	if err := os.WriteFile(vcfPath, []byte(vcfContent), 0o644); err != nil {
		t.Fatal(err)
	}
	catalogPath := filepath.Join(personDir, "genome-config.toml")
	validCatalog := "name = \"Alice\"\n"
	if err := os.WriteFile(catalogPath, []byte(validCatalog), 0o644); err != nil {
		t.Fatal(err)
	}
	regPath := filepath.Join(base, "library.json")
	if err := os.WriteFile(regPath, []byte(`{"version":1,"people":{},"files":{}}`), 0o644); err != nil {
		t.Fatal(err)
	}

	cfgPath := filepath.Join(base, "config.toml")
	fastCrypto := fastTestPasswordCrypto()
	hash, err := fastCrypto.HashPassword("test-password-123")
	if err != nil {
		t.Fatal(err)
	}
	if err := auth.WriteRemoteAccessConfig(cfgPath, true, hash); err != nil {
		t.Fatal(err)
	}

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
		RegistryPath: regPath,
	})

	srv, err := New(Config{
		APIToken:       testDesktopToken,
		ConfigFilePath: cfgPath,
		PasswordCrypto: &fastCrypto,
		NativeLibrary:  libSvc,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	remoteCookie := makeRemoteSessionCookie(t, ts, ts.Client())

	fileID := library.PathID(vcfPath)
	downloadURL := fmt.Sprintf("%s/api/next/files/library/%s/download", ts.URL, fileID)
	doRemoteDownload := func() (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodGet, downloadURL, nil)
		req.AddCookie(remoteCookie)
		req.Header.Set("X-Forwarded-For", "10.0.0.5")
		resp, derr := ts.Client().Do(req)
		if derr != nil {
			t.Fatal(derr)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, string(b)
	}

	// 1. Initially visible file downloads cleanly for the remote session.
	resp, body := doRemoteDownload()
	if resp.StatusCode != http.StatusOK || body != vcfContent {
		t.Fatalf("expected initial remote download 200, got status=%d body=%q", resp.StatusCode, body)
	}

	// 2. Person catalog becomes corrupt/unreadable -> previously known file ID MUST be refused.
	if err := os.WriteFile(catalogPath, []byte("name = [unterminated"), 0o644); err != nil {
		t.Fatal(err)
	}
	libSvc.Invalidate()
	resp, body = doRemoteDownload()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 when person catalog becomes unreadable, got status=%d body=%q", resp.StatusCode, body)
	}

	// 3. Restore valid catalog -> remote download succeeds again.
	if err := os.WriteFile(catalogPath, []byte(validCatalog), 0o644); err != nil {
		t.Fatal(err)
	}
	libSvc.Invalidate()
	resp, body = doRemoteDownload()
	if resp.StatusCode != http.StatusOK || body != vcfContent {
		t.Fatalf("expected restored remote download 200, got status=%d body=%q", resp.StatusCode, body)
	}

	// 4. Registry becomes corrupt/unreadable -> remote download MUST fail closed with 503.
	if err := os.WriteFile(regPath, []byte("{not-valid-json"), 0o644); err != nil {
		t.Fatal(err)
	}
	libSvc.Invalidate()
	resp, body = doRemoteDownload()
	if resp.StatusCode != http.StatusServiceUnavailable {
		t.Fatalf("expected 503 when registry becomes unreadable, got status=%d body=%q", resp.StatusCode, body)
	}
}

// Findings 2 & 3 (P0): Remote report/variant lookups redact host paths on both success and
// malformed-artifact errors, refuse online-only files before calling lookup, and pass pinned
// artifact identity to Python.
func TestRemoteSavedReportAndVariantsRedactPathsAndPinIdentity(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "secret-host-folder")
	jobsDir := filepath.Join(base, "jobs")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	reportFile := filepath.Join(allowedDir, "alice_personal_report.json")
	if err := os.WriteFile(reportFile, []byte(`{"schema":"wgsextract.personal_report/1","sections":{}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	reportInfo, err := os.Stat(reportFile)
	if err != nil {
		t.Fatal(err)
	}

	variantsFile := filepath.Join(allowedDir, "alice_variants.tsv")
	if err := os.WriteFile(variantsFile, []byte("chrom\tpos\tgene\nchr1\t100\tBRCA1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	variantsInfo, err := os.Stat(variantsFile)
	if err != nil {
		t.Fatal(err)
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			if spec.Request.Op == "report/make" {
				return map[string]any{
					"schema":    "wgsextract.result/1",
					"command":   "report make",
					"status":    "ok",
					"exit_code": 0,
					"outputs": []any{
						map[string]any{
							"path":           reportFile,
							"canonical_path": reportFile,
							"role":           "report_json",
							"exists":         true,
							"size_bytes":     reportInfo.Size(),
							"mtime":          reportInfo.ModTime().UTC().Format(time.RFC3339Nano),
						},
					},
				}
			}
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "vcf export",
				"status":    "ok",
				"exit_code": 0,
				"outputs": []any{
					map[string]any{
						"path":           variantsFile,
						"canonical_path": variantsFile,
						"role":           "variant_table",
						"exists":         true,
						"size_bytes":     variantsInfo.Size(),
						"mtime":          variantsInfo.ModTime().UTC().Format(time.RFC3339Nano),
					},
				},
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

	reportSnap, err := mgr.Submit(jobs.SubmitRequest{Op: "report/make", Kind: jobs.KindJob, Params: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), reportSnap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	variantsSnap, err := mgr.Submit(jobs.SubmitRequest{Op: "vcf/export", Kind: jobs.KindJob, Params: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), variantsSnap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	var onlineFlag atomic.Bool
	var forceMalformed atomic.Bool
	pref := &lookupCapturePreflight{
		runLookupFn: func(_ context.Context, name string, args map[string]any, pctx jobs.PreflightContext) (jobs.LookupResult, error) {
			p, _ := args["path"].(string)
			if forceMalformed.Load() {
				return nil, &jobs.RequestError{
					Status:  http.StatusBadRequest,
					Code:    "usage",
					Message: fmt.Sprintf("%s has malformed content: bad syntax", p),
				}
			}
			if name == "report_section" {
				return jobs.LookupDocument{
					"path":      p,
					"generated": "2026-01-01T00:00:00Z",
					"sample":    "Alice",
					"sections": map[string]any{
						"overview": map[string]any{
							"status":   "ok",
							"summary":  "Complete",
							"manifest": filepath.Join(allowedDir, "run.manifest.json"),
						},
					},
				}, nil
			}
			return &jobs.VariantPage{Path: p, Rows: []map[string]any{{"gene": "BRCA1", "pos": 100}}}, nil
		},
	}

	cfgPath := filepath.Join(base, "config.toml")
	fastCrypto := fastTestPasswordCrypto()
	hash, err := fastCrypto.HashPassword("test-password-123")
	if err != nil {
		t.Fatal(err)
	}
	if err := auth.WriteRemoteAccessConfig(cfgPath, true, hash); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		ConfigFilePath:     cfgPath,
		PasswordCrypto:     &fastCrypto,
		NativeJobManager:   mgr,
		PreflightEvaluator: pref,
		PreflightAllowed:   []string{allowedDir},
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			return onlineFlag.Load(), nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	remoteCookie := makeRemoteSessionCookie(t, ts, ts.Client())

	doRemoteGet := func(path string) (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		req.AddCookie(remoteCookie)
		req.Header.Set("X-Forwarded-For", "10.0.0.5")
		resp, gerr := ts.Client().Do(req)
		if gerr != nil {
			t.Fatal(gerr)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, string(b)
	}

	// 1. Online-only check refuses lookup BEFORE calling RunLookup.
	onlineFlag.Store(true)
	resp, raw := doRemoteGet(fmt.Sprintf("/api/next/jobs/%s/report", reportSnap.ID()))
	if resp.StatusCode != http.StatusConflict || !strings.Contains(raw, "file_online_only") {
		t.Fatalf("expected 409 file_online_only, got status=%d body=%s", resp.StatusCode, raw)
	}
	if strings.Contains(raw, "secret-host-folder") || strings.Contains(raw, allowedDir) {
		t.Fatalf("online-only error leaked host path: %s", raw)
	}
	if pref.lookupCalls != 0 {
		t.Fatalf("expected 0 lookup calls for online-only artifact, got %d", pref.lookupCalls)
	}
	onlineFlag.Store(false)

	// 2. Remote report success: zero host paths, no "path" key, ExpectedIdentity pinned.
	resp, raw = doRemoteGet(fmt.Sprintf("/api/next/jobs/%s/report", reportSnap.ID()))
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 remote report, got status=%d body=%s", resp.StatusCode, raw)
	}
	if strings.Contains(raw, "secret-host-folder") || strings.Contains(raw, allowedDir) || strings.Contains(raw, `"path"`) {
		t.Fatalf("remote report response leaked host path: %s", raw)
	}
	if pref.lastLookupCtx.ExpectedIdentity == nil || pref.lastLookupCtx.ExpectedIdentity.Size != reportInfo.Size() {
		t.Fatalf("expected pinned ExpectedIdentity with size=%d, got %+v", reportInfo.Size(), pref.lastLookupCtx.ExpectedIdentity)
	}

	// 3. Remote variants success: zero host paths, no "path" key, ExpectedIdentity pinned.
	resp, raw = doRemoteGet(fmt.Sprintf("/api/next/jobs/%s/variants", variantsSnap.ID()))
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 remote variants, got status=%d body=%s", resp.StatusCode, raw)
	}
	if strings.Contains(raw, "secret-host-folder") || strings.Contains(raw, allowedDir) || strings.Contains(raw, `"path"`) {
		t.Fatalf("remote variants response leaked host path: %s", raw)
	}
	if !strings.Contains(raw, "BRCA1") {
		t.Fatalf("expected variant row in remote response, got: %s", raw)
	}
	if pref.lastLookupCtx.ExpectedIdentity == nil || pref.lastLookupCtx.ExpectedIdentity.Size != variantsInfo.Size() {
		t.Fatalf("expected pinned ExpectedIdentity with size=%d, got %+v", variantsInfo.Size(), pref.lastLookupCtx.ExpectedIdentity)
	}

	// 4. Malformed report & variants errors for remote session: path-free errors!
	forceMalformed.Store(true)
	resp, raw = doRemoteGet(fmt.Sprintf("/api/next/jobs/%s/report", reportSnap.ID()))
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 malformed remote report, got status=%d body=%s", resp.StatusCode, raw)
	}
	if strings.Contains(raw, "secret-host-folder") || strings.Contains(raw, allowedDir) || strings.Contains(raw, "alice_personal_report.json") {
		t.Fatalf("malformed remote report error leaked host path: %s", raw)
	}

	resp, raw = doRemoteGet(fmt.Sprintf("/api/next/jobs/%s/variants", variantsSnap.ID()))
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 malformed remote variants, got status=%d body=%s", resp.StatusCode, raw)
	}
	if strings.Contains(raw, "secret-host-folder") || strings.Contains(raw, allowedDir) || strings.Contains(raw, "alice_variants.tsv") {
		t.Fatalf("malformed remote variants error leaked host path: %s", raw)
	}

	// 5. Desktop session still sees normal "path" on success.
	forceMalformed.Store(false)
	desktopReq, _ := http.NewRequest(http.MethodGet, ts.URL+fmt.Sprintf("/api/next/jobs/%s/variants", variantsSnap.ID()), nil)
	desktopReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	desktopResp, derr := ts.Client().Do(desktopReq)
	if derr != nil {
		t.Fatal(derr)
	}
	desktopRaw, _ := io.ReadAll(desktopResp.Body)
	desktopResp.Body.Close()
	if desktopResp.StatusCode != http.StatusOK || !strings.Contains(string(desktopRaw), `"path"`) {
		t.Fatalf("expected desktop variants to include path, got status=%d body=%s", desktopResp.StatusCode, string(desktopRaw))
	}
}

// Finding 4 (P1): Working-copy inventory and deletion must drop revoked roots immediately
// after a folder removal is applied without restarting the daemon.
func TestWorkingCopiesReflectRevokedRootsWithoutRestart(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	rootA := filepath.Join(base, "root-a")
	rootB := filepath.Join(base, "root-b")
	jobsDir := filepath.Join(base, "jobs")
	if err := os.MkdirAll(rootA, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(rootB, 0o755); err != nil {
		t.Fatal(err)
	}
	cfgPath := filepath.Join(base, "config.toml")
	initialTOML := fmt.Sprintf("server_allowed_paths = [%q, %q]\n", rootA, rootB)
	if err := os.WriteFile(cfgPath, []byte(initialTOML), 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{rootA, rootB},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{rootA, rootB},
		RegistryPath: filepath.Join(base, "library.json"),
	})
	pref := &lookupCapturePreflight{}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		ConfigFilePath:     cfgPath,
		NativeJobManager:   mgr,
		NativeLibrary:      libSvc,
		PreflightEvaluator: pref,
		PreflightAllowed:   []string{rootA, rootB},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// Initially both roots are passed to ListWorkingCopies.
	resp, _ := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/working-copies", nil, headers)
	if resp.StatusCode != http.StatusOK || len(pref.lastAllowed) != 2 {
		t.Fatalf("expected 2 initial roots, got status=%d allowed=%v", resp.StatusCode, pref.lastAllowed)
	}

	// Remove rootB via settings mutation (without restarting the daemon!).
	updatedTOML := fmt.Sprintf("server_allowed_paths = [%q]\n", rootA)
	if err := os.WriteFile(cfgPath, []byte(updatedTOML), 0o600); err != nil {
		t.Fatal(err)
	}
	ws := srv.snapshotWorkspace()
	if status := srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath); status != "applied" {
		t.Fatalf("expected applyAllowedRoots=applied, got %q", status)
	}

	// GET /v1/working-copies MUST now see ONLY rootA (rootB revoked).
	resp, _ = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/working-copies", nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/working-copies status=%d", resp.StatusCode)
	}
	if len(pref.lastAllowed) != 1 || pref.lastAllowed[0] != rootA {
		t.Fatalf("GET /v1/working-copies retained revoked root: got %v, want [%s]", pref.lastAllowed, rootA)
	}

	// DELETE /v1/working-copies/{id} MUST also see ONLY rootA.
	wcID := strings.Repeat("b", 64)
	resp, _ = doJSON(t, ts.Client(), http.MethodDelete, ts.URL+"/v1/working-copies/"+wcID, nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("DELETE /v1/working-copies status=%d", resp.StatusCode)
	}
	if len(pref.lastAllowed) != 1 || pref.lastAllowed[0] != rootA {
		t.Fatalf("DELETE /v1/working-copies retained revoked root: got %v, want [%s]", pref.lastAllowed, rootA)
	}
}

// Finding 5 (P1): In mixed mode (native manager + upstream), an active or unavailable
// upstream job server must still defer a restart even when the native manager is idle.
func TestMixedModeRestartDefersWhenUpstreamBusyOrUnavailable(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	cfgPath := filepath.Join(base, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("[server]\nallowed_paths = []\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	admissionEntered := make(chan struct{})
	releaseAdmission := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseAdmission) }) }
	defer release()
	var mode atomic.Int32 // 0 = running job, 1 = unavailable (500), 2 = idle
	upSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/ops/info/ping" && r.Method == http.MethodPost {
			close(admissionEntered)
			<-releaseAdmission
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"id":"proxy-1","status":"queued"}`))
			return
		}
		if r.URL.Path != "/v1/jobs" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		switch mode.Load() {
		case 0:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"jobs":[{"id":"batch-1","status":"running"}]}`))
		case 1:
			w.WriteHeader(http.StatusInternalServerError)
		case 2:
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"jobs":[{"id":"batch-1","status":"succeeded"}]}`))
		}
	}))
	defer upSrv.Close()
	upURL, err := url.Parse(upSrv.URL)
	if err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs"),
		Allowed: []string{},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	var stopCalls, startCalls atomic.Int32
	srv, err := New(Config{
		APIToken:         testDesktopToken,
		ConfigFilePath:   cfgPath,
		UpstreamURL:      upURL,
		UpstreamToken:    "up-tok",
		NativeJobManager: mgr,
		JobServerLifecycle: &JobServerLifecycle{
			Stop: func(context.Context) error {
				stopCalls.Add(1)
				return nil
			},
			Start: func(context.Context) (*url.URL, string, bool, error) {
				startCalls.Add(1)
				return upURL, "up-tok-2", false, nil
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// 1. Upstream has a running job while native manager is idle -> MUST defer, NEVER stop!
	mode.Store(0)
	ws := srv.snapshotWorkspace()
	if got := srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath); got != "deferred" {
		t.Fatalf("expected deferred when upstream has running job, got %q", got)
	}
	if stopCalls.Load() != 0 {
		t.Fatalf("lifecycle.Stop was called while upstream job was running!")
	}

	// 2. Upstream unavailable (500) -> MUST defer, NEVER stop!
	mode.Store(1)
	ws = srv.snapshotWorkspace()
	if got := srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath); got != "deferred" {
		t.Fatalf("expected deferred when upstream is unavailable, got %q", got)
	}
	if stopCalls.Load() != 0 {
		t.Fatalf("lifecycle.Stop was called while upstream was unavailable!")
	}

	// 3. Idle listing must not permit restart while a delivered proxy admission is pending.
	mode.Store(2)
	ws = srv.snapshotWorkspace()
	admissionRec := httptest.NewRecorder()
	admissionDone := make(chan struct{})
	go func() {
		defer close(admissionDone)
		req := desktopJSONRequest(context.Background(), http.MethodPost, "/v1/ops/info/ping", []byte(`{}`), nil)
		srv.Handler().ServeHTTP(admissionRec, req)
	}()
	defer func() {
		release()
		<-admissionDone
	}()
	select {
	case <-admissionEntered:
	case <-admissionDone:
		t.Fatalf("admission ended before upstream: status=%d body=%s", admissionRec.Code, admissionRec.Body)
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for admission")
	}
	select {
	case ws.admissionGate <- struct{}{}:
		<-ws.admissionGate
		t.Error("restart admission gate is free while delivered proxy submission is pending")
	default:
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if got := srv.applyAllowedRoots(ctx, ws.generation, cfgPath); got != "deferred" {
		t.Errorf("expected deferred during pending proxy admission, got %q", got)
	}
	if stopCalls.Load() != 0 || startCalls.Load() != 0 {
		t.Error("restart lifecycle ran before delivered proxy admission drained")
	}
	release()
	<-admissionDone
	if admissionRec.Code != http.StatusAccepted {
		t.Fatalf("proxy admission: got %d %s", admissionRec.Code, admissionRec.Body.String())
	}

	// Admission has drained and the job is terminal: the same idle restart now applies.
	if got := srv.applyAllowedRoots(context.Background(), ws.generation, cfgPath); got != "applied" {
		t.Fatalf("expected applied when both owners are idle, got %q", got)
	}
	if stopCalls.Load() != 1 || startCalls.Load() != 1 {
		t.Fatalf("expected 1 stop + 1 start, got stop=%d start=%d", stopCalls.Load(), startCalls.Load())
	}
}

// Finding 6 (P1): A saved-artifact lookup paused across a NativeJobManager swap must not
// return the retired workspace's report (and links cancellation to ws.ctx).
func TestSavedArtifactLookupPausedAcrossManagerSwapRefusesStaleReport(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	reportFile := filepath.Join(allowedDir, "old_personal_report.json")
	if err := os.WriteFile(reportFile, []byte(`{"schema":"wgsextract.personal_report/1","sections":{}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(reportFile)
	if err != nil {
		t.Fatal(err)
	}

	spawner := &staticResultSpawner{
		buildResult: func(jobs.WorkerLaunchSpec) map[string]any {
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "report make",
				"status":    "ok",
				"exit_code": 0,
				"outputs": []any{
					map[string]any{
						"path":           reportFile,
						"canonical_path": reportFile,
						"role":           "report_json",
						"exists":         true,
						"size_bytes":     info.Size(),
						"mtime":          info.ModTime().UTC().Format(time.RFC3339Nano),
					},
				},
			}
		},
	}

	mgr1, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs1"),
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr1.Close(context.Background())

	mgr2, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs2"),
		Allowed: []string{allowedDir},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr2.Close(context.Background())

	snap, err := mgr1.Submit(jobs.SubmitRequest{Op: "report/make", Kind: jobs.KindJob, Params: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr1.Wait(context.Background(), snap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// Subtest A: swap with cancelExistingStreams=true cancels lookupCtx and returns 409 workspace_changed.
	t.Run("swap_with_cancel", func(t *testing.T) {
		entered := make(chan struct{})
		ctxCancelled := make(chan bool, 1)
		pref := &lookupCapturePreflight{
			runLookupFn: func(ctx context.Context, _ string, _ map[string]any, _ jobs.PreflightContext) (jobs.LookupResult, error) {
				close(entered)
				select {
				case <-ctx.Done():
					ctxCancelled <- true
					return nil, ctx.Err()
				case <-time.After(3 * time.Second):
					ctxCancelled <- false
					return jobs.LookupDocument{"sample": "STALE-OLD-REPORT"}, nil
				}
			},
		}
		srv, serr := New(Config{
			APIToken:           testDesktopToken,
			NativeJobManager:   mgr1,
			PreflightEvaluator: pref,
			PreflightAllowed:   []string{allowedDir},
		})
		if serr != nil {
			t.Fatal(serr)
		}
		defer srv.Close()
		ts, _ := startDesktopTestServer(t, srv)

		done := make(chan struct {
			status int
			body   string
		}, 1)
		go func() {
			req, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/jobs/%s/report", ts.URL, snap.ID()), nil)
			req.Header.Set(auth.APITokenHeader, testDesktopToken)
			resp, rerr := ts.Client().Do(req)
			if rerr != nil {
				done <- struct {
					status int
					body   string
				}{0, rerr.Error()}
				return
			}
			b, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			done <- struct {
				status int
				body   string
			}{resp.StatusCode, string(b)}
		}()

		select {
		case <-entered:
		case result := <-done:
			t.Fatalf("report ended before lookup: %+v", result)
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for lookup")
		}
		srv.UpdateNativeJobManager(mgr2, true)
		if !<-ctxCancelled {
			t.Fatal("expected lookup context to be cancelled when workspace swapped")
		}
		res := <-done
		if res.status != http.StatusConflict || !strings.Contains(res.body, "workspace_changed") || strings.Contains(res.body, "STALE-OLD-REPORT") {
			t.Fatalf("expected 409 workspace_changed without stale report, got status=%d body=%s", res.status, res.body)
		}
	})

	// Subtest B: swap with cancelExistingStreams=false still refuses stale report via post-lookup generation check.
	t.Run("swap_without_cancel_still_refuses_stale_result", func(t *testing.T) {
		entered := make(chan struct{})
		release := make(chan struct{})
		releaseLookup := sync.OnceFunc(func() { close(release) })
		pref := &lookupCapturePreflight{
			runLookupFn: func(_ context.Context, _ string, _ map[string]any, _ jobs.PreflightContext) (jobs.LookupResult, error) {
				close(entered)
				<-release
				return jobs.LookupDocument{"sample": "STALE-OLD-REPORT"}, nil
			},
		}
		srv, serr := New(Config{
			APIToken:           testDesktopToken,
			NativeJobManager:   mgr1,
			PreflightEvaluator: pref,
			PreflightAllowed:   []string{allowedDir},
		})
		if serr != nil {
			t.Fatal(serr)
		}
		defer srv.Close()
		ts, _ := startDesktopTestServer(t, srv)
		defer releaseLookup()

		done := make(chan struct {
			status int
			body   string
		}, 1)
		go func() {
			req, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/jobs/%s/report", ts.URL, snap.ID()), nil)
			req.Header.Set(auth.APITokenHeader, testDesktopToken)
			resp, rerr := ts.Client().Do(req)
			if rerr != nil {
				done <- struct {
					status int
					body   string
				}{0, rerr.Error()}
				return
			}
			b, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			done <- struct {
				status int
				body   string
			}{resp.StatusCode, string(b)}
		}()

		select {
		case <-entered:
		case result := <-done:
			t.Fatalf("report ended before lookup: %+v", result)
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for lookup")
		}
		srv.UpdateNativeJobManager(mgr2, false)
		releaseLookup()
		res := <-done
		if res.status != http.StatusConflict || !strings.Contains(res.body, "workspace_changed") || strings.Contains(res.body, "STALE-OLD-REPORT") {
			t.Fatalf("expected 409 workspace_changed without stale report, got status=%d body=%s", res.status, res.body)
		}
	})
}

// Findings 7 & 8 (P1): Guided source lookup enforces VCF single-sample metrics, sample-selector
// parameters, single-sample complete BAM/CRAM alignment evidence for report operations, and
// selects the latest-finished job when creation and completion orders differ.
func TestGuidedSourceLookupSampleIdentityAndLatestFinishOrder(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	writeTrackedFile := func(name string, data []byte) (string, map[string]any) {
		p := filepath.Join(allowedDir, name)
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
		// Backdate slightly so mtime <= finishedTime.
		past := time.Now().Add(-10 * time.Second).Truncate(time.Millisecond)
		if err := os.Chtimes(p, past, past); err != nil {
			t.Fatal(err)
		}
		st, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		return p, map[string]any{
			"path":           p,
			"canonical_path": p,
			"fingerprint":    testWGSEFP1(t, data),
			"exists":         true,
			"size_bytes":     st.Size(),
			"mtime":          st.ModTime().UTC().Format(time.RFC3339Nano),
		}
	}

	vcfPath, vcfRec := writeTrackedFile("sample.vcf", []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\n"))
	vcfRec["kind"] = "vcf"

	singleBAMPath, singleBAMRec := writeTrackedFile("single.bam", buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg1\tSM:Alice\n"))
	singleBAMRec["kind"] = "bam"
	singleBAMRec["artifact"] = map[string]any{"samples": []string{"Alice"}}

	multiBAMPath, multiBAMRec := writeTrackedFile("multi.bam", buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg1\tSM:Alice\n@RG\tID:rg2\tSM:Bob\n"))
	multiBAMRec["kind"] = "bam"
	multiBAMRec["artifact"] = map[string]any{"samples": []string{"Alice"}}

	incompleteBAMPath, incompleteBAMRec := writeTrackedFile("incomplete.bam", buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg1\tSM:Alice\n@RG\tID:rg2\tLB:lib2\n"))
	incompleteBAMRec["kind"] = "bam"
	incompleteBAMRec["artifact"] = map[string]any{"samples": []string{"Alice"}}

	_, out1 := writeTrackedFile("out1.json", []byte(`{"run":1}`))
	_, out2 := writeTrackedFile("out2.json", []byte(`{"run":2}`))
	_, out3 := writeTrackedFile("out3.json", []byte(`{"run":3}`))
	_, out4 := writeTrackedFile("out4.json", []byte(`{"run":4}`))
	_, out5 := writeTrackedFile("out5.json", []byte(`{"run":5}`))
	_, out6 := writeTrackedFile("out6.json", []byte(`{"run":6}`))
	_, out7 := writeTrackedFile("out7.json", []byte(`{"run":7}`))

	var mu sync.Mutex
	resultsByTag := map[string]map[string]any{
		"vcf_unknown_ms": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out1},
		},
		"vcf_true_ms": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out2},
			"metrics": map[string]any{"vcf_multisample": true},
		},
		"vcf_false_ms_slow": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out3},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"vcf_false_ms_fast": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out4},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"bam_multi": {
			"schema": "wgsextract.result/1", "command": "lineage mt", "status": "ok", "exit_code": 0,
			"inputs": []any{multiBAMRec}, "outputs": []any{out5},
		},
		"bam_incomplete": {
			"schema": "wgsextract.result/1", "command": "lineage mt", "status": "ok", "exit_code": 0,
			"inputs": []any{incompleteBAMRec}, "outputs": []any{out6},
		},
		"bam_single": {
			"schema": "wgsextract.result/1", "command": "lineage mt", "status": "ok", "exit_code": 0,
			"inputs": []any{singleBAMRec}, "outputs": []any{out7},
		},
	}

	releaseSlow := make(chan struct{})
	slowStarted := make(chan struct{})
	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			tag, _ := spec.Request.Params["_tag"].(string)
			if tag == "vcf_false_ms_slow" {
				close(slowStarted)
				<-releaseSlow
			}
			mu.Lock()
			defer mu.Unlock()
			return resultsByTag[tag]
		},
	}

	var clockMu sync.Mutex
	curTime := time.Now().UTC().Truncate(time.Second)
	setClock := func(tVal time.Time) {
		clockMu.Lock()
		curTime = tVal
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs"),
		Allowed: []string{allowedDir},
		MaxJobs: 4,
		Now:     nowFn,
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	querySource := func(src string) []map[string]any {
		resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source="+url.QueryEscape(src), nil, headers)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/jobs?source=%s failed: status=%d body=%v", src, resp.StatusCode, body)
		}
		rawJobs, ok := body["jobs"].([]any)
		if !ok {
			t.Fatalf("invalid jobs array: %v", body)
		}
		out := make([]map[string]any, 0, len(rawJobs))
		for _, item := range rawJobs {
			m, ok := item.(map[string]any)
			if !ok {
				t.Fatalf("invalid job entry: %v", item)
			}
			out = append(out, m)
		}
		return out
	}

	// 1. VCF with missing vcf_multisample -> MUST be omitted.
	jUnknown, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/y", Kind: jobs.KindJob, Params: map[string]any{"input": vcfPath, "_tag": "vcf_unknown_ms"}})
	if err != nil {
		t.Fatal(err)
	}
	if done, err := mgr.Wait(context.Background(), jUnknown.ID(), 5*time.Second); err != nil || done.Status() != jobs.StatusSucceeded {
		t.Fatalf("fixture did not succeed: snapshot=%v err=%v", done, err)
	}
	if got := querySource(vcfPath); len(got) != 0 {
		t.Fatalf("expected VCF without vcf_multisample=false to be omitted, got %v", got)
	}

	// 2. VCF with vcf_multisample=true -> MUST be omitted.
	jMulti, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/y", Kind: jobs.KindJob, Params: map[string]any{"input": vcfPath, "_tag": "vcf_true_ms"}})
	if err != nil {
		t.Fatal(err)
	}
	if done, err := mgr.Wait(context.Background(), jMulti.ID(), 5*time.Second); err != nil || done.Status() != jobs.StatusSucceeded {
		t.Fatalf("fixture did not succeed: snapshot=%v err=%v", done, err)
	}
	if got := querySource(vcfPath); len(got) != 0 {
		t.Fatalf("expected multisample VCF to be omitted, got %v", got)
	}

	// 3. VCF with proband_sample selector -> MUST be omitted even when vcf_multisample=false.
	jSel, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/y", Kind: jobs.KindJob, Params: map[string]any{"input": vcfPath, "proband_sample": "Alice", "_tag": "vcf_false_ms_fast"}})
	if err != nil {
		t.Fatal(err)
	}
	if done, err := mgr.Wait(context.Background(), jSel.ID(), 5*time.Second); err != nil || done.Status() != jobs.StatusSucceeded {
		t.Fatalf("fixture did not succeed: snapshot=%v err=%v", done, err)
	}
	if got := querySource(vcfPath); len(got) != 0 {
		t.Fatalf("expected proband_sample job to be omitted, got %v", got)
	}

	slowDir := filepath.Join(allowedDir, "out-slow")
	fastDir := filepath.Join(allowedDir, "out-fast")
	if err := os.MkdirAll(slowDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(fastDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// 4. Finding 8: Creation order != completion order!
	// Submit jSlow FIRST at T+10s; submit jFast SECOND at T+20s and finish it at T+30s;
	// advance clock to T+40s and release jSlow so jSlow finishes AFTER jFast!
	baseTime := curTime
	setClock(baseTime.Add(10 * time.Second))
	jSlow, err := mgr.Submit(jobs.SubmitRequest{
		Op:           "lineage/y",
		Kind:         jobs.KindJob,
		Params:       map[string]any{"input": vcfPath, "_tag": "vcf_false_ms_slow"},
		WriteFolders: []string{slowDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-slowStarted
	setClock(baseTime.Add(20 * time.Second))
	jFast, err := mgr.Submit(jobs.SubmitRequest{
		Op:           "lineage/y",
		Kind:         jobs.KindJob,
		Params:       map[string]any{"input": vcfPath, "_tag": "vcf_false_ms_fast"},
		WriteFolders: []string{fastDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	doneFast, err := mgr.Wait(context.Background(), jFast.ID(), 5*time.Second)
	if err != nil || doneFast.Status() != jobs.StatusSucceeded {
		t.Fatalf("expected jFast to succeed before jSlow released: err=%v status=%v", err, doneFast.Status())
	}
	setClock(baseTime.Add(40 * time.Second))
	close(releaseSlow)
	doneSlow, err := mgr.Wait(context.Background(), jSlow.ID(), 5*time.Second)
	if err != nil || doneSlow.Status() != jobs.StatusSucceeded {
		t.Fatalf("expected jSlow to succeed: err=%v status=%v", err, doneSlow.Status())
	}
	if !(doneSlow.View(jobs.ViewOptions{}).Created < doneFast.View(jobs.ViewOptions{}).Created &&
		doneSlow.View(jobs.ViewOptions{}).Finished > doneFast.View(jobs.ViewOptions{}).Finished) {
		t.Fatalf("expected jSlow created before jFast and finished after jFast: slow=(%s -> %s), fast=(%s -> %s)",
			doneSlow.View(jobs.ViewOptions{}).Created, doneSlow.View(jobs.ViewOptions{}).Finished,
			doneFast.View(jobs.ViewOptions{}).Created, doneFast.View(jobs.ViewOptions{}).Finished)
	}
	gotVCF := querySource(vcfPath)
	if len(gotVCF) != 1 || gotVCF[0]["id"] != jSlow.ID() {
		t.Fatalf("expected latest-finished job %s (created earlier, finished later), got %v (fast=%s)", jSlow.ID(), gotVCF, jFast.ID())
	}

	// Also verify sequential newer run overrides earlier run (distinct outputs).
	setClock(baseTime.Add(60 * time.Second))
	jNewest, err := mgr.Submit(jobs.SubmitRequest{
		Op:           "lineage/y",
		Kind:         jobs.KindJob,
		Params:       map[string]any{"input": vcfPath, "_tag": "vcf_false_ms_fast"},
		WriteFolders: []string{fastDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	doneNewest, err := mgr.Wait(context.Background(), jNewest.ID(), 5*time.Second)
	if err != nil || doneNewest.Status() != jobs.StatusSucceeded {
		t.Fatalf("expected jNewest to succeed: err=%v status=%v", err, doneNewest.Status())
	}
	gotVCF2 := querySource(vcfPath)
	if len(gotVCF2) != 1 || gotVCF2[0]["id"] != jNewest.ID() {
		t.Fatalf("expected latest sequential job %s to replace %s, got %v", jNewest.ID(), jSlow.ID(), gotVCF2)
	}

	// 5. Report op on multi-sample BAM -> MUST be omitted.
	jBamMulti, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/mt", Kind: jobs.KindJob, Params: map[string]any{"input": multiBAMPath, "_tag": "bam_multi"}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), jBamMulti.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	if got := querySource(multiBAMPath); len(got) != 0 {
		t.Fatalf("expected multi-sample BAM report to be omitted, got %v", got)
	}

	// 6. Report op on BAM with unnamed @RG -> MUST be omitted.
	jBamInc, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/mt", Kind: jobs.KindJob, Params: map[string]any{"input": incompleteBAMPath, "_tag": "bam_incomplete"}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), jBamInc.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	if got := querySource(incompleteBAMPath); len(got) != 0 {
		t.Fatalf("expected incomplete-RG BAM report to be omitted, got %v", got)
	}

	// 7. Report op on verified single-sample complete BAM -> ACCEPTED!
	jBamSingle, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/mt", Kind: jobs.KindJob, Params: map[string]any{"input": singleBAMPath, "_tag": "bam_single"}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), jBamSingle.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	gotSingle := querySource(singleBAMPath)
	if len(gotSingle) != 1 || gotSingle[0]["id"] != jBamSingle.ID() {
		t.Fatalf("expected verified single-sample BAM job %s, got %v", jBamSingle.ID(), gotSingle)
	}
}

// Finding 10 (P2): Native log download shares ETag / Accept-Ranges / If-Range resume parity
// with /v1/jobs/{id}/log?raw=1.
func TestNativeLogDownloadSharesETagAndIfRangeParity(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	spawner := &staticResultSpawner{
		buildResult: func(jobs.WorkerLaunchSpec) map[string]any {
			return map[string]any{"schema": "wgsextract.result/1", "command": "tools list", "status": "ok", "exit_code": 0}
		},
	}
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs"),
		Allowed: []string{},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Submit(jobs.SubmitRequest{Op: "tools/list", Kind: jobs.KindQuery, Params: map[string]any{}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	// Fetch ETag from /v1/jobs/{id}/log?raw=1.
	rawReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/v1/jobs/%s/log?raw=1", ts.URL, snap.ID()), nil)
	rawReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	rawResp, err := ts.Client().Do(rawReq)
	if err != nil {
		t.Fatal(err)
	}
	rawBody, _ := io.ReadAll(rawResp.Body)
	rawResp.Body.Close()
	v1ETag := rawResp.Header.Get("ETag")
	if rawResp.StatusCode != http.StatusOK || v1ETag == "" {
		t.Fatalf("unexpected /v1 raw log response: status=%d etag=%q", rawResp.StatusCode, v1ETag)
	}

	// Fetch /api/next/files/logs/{id}/download and confirm identical ETag + Accept-Ranges.
	dlReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/files/logs/%s/download", ts.URL, snap.ID()), nil)
	dlReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	dlResp, err := ts.Client().Do(dlReq)
	if err != nil {
		t.Fatal(err)
	}
	dlBody, _ := io.ReadAll(dlResp.Body)
	dlResp.Body.Close()
	if dlResp.StatusCode != http.StatusOK || dlResp.Header.Get("ETag") != v1ETag || dlResp.Header.Get("Accept-Ranges") != "bytes" {
		t.Fatalf("download log ETag/Accept-Ranges mismatch: status=%d etag=%q want=%q accept=%q",
			dlResp.StatusCode, dlResp.Header.Get("ETag"), v1ETag, dlResp.Header.Get("Accept-Ranges"))
	}
	if !bytes.Equal(dlBody, rawBody) {
		t.Fatalf("download log body mismatch: %q vs %q", dlBody, rawBody)
	}

	// Matching If-Range + Range -> 206 Partial Content.
	partReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/files/logs/%s/download", ts.URL, snap.ID()), nil)
	partReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	partReq.Header.Set("Range", "bytes=0-5")
	partReq.Header.Set("If-Range", v1ETag)
	partResp, err := ts.Client().Do(partReq)
	if err != nil {
		t.Fatal(err)
	}
	partBody, _ := io.ReadAll(partResp.Body)
	partResp.Body.Close()
	if partResp.StatusCode != http.StatusPartialContent || string(partBody) != string(rawBody[:6]) {
		t.Fatalf("expected 206 partial content %q, got status=%d body=%q", rawBody[:6], partResp.StatusCode, partBody)
	}

	// Stale If-Range + Range -> 200 OK full body.
	staleReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/files/logs/%s/download", ts.URL, snap.ID()), nil)
	staleReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	staleReq.Header.Set("Range", "bytes=0-5")
	staleReq.Header.Set("If-Range", `"stale-etag"`)
	staleResp, err := ts.Client().Do(staleReq)
	if err != nil {
		t.Fatal(err)
	}
	staleBody, _ := io.ReadAll(staleResp.Body)
	staleResp.Body.Close()
	if staleResp.StatusCode != http.StatusOK || !bytes.Equal(staleBody, rawBody) {
		t.Fatalf("expected 200 full body on stale If-Range, got status=%d len=%d want=%d", staleResp.StatusCode, len(staleBody), len(rawBody))
	}
}
