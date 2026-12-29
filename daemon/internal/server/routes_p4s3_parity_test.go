package server

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/library"
)

type stubServerQueryPreflight struct {
	capsCalls int
	caps      *jobs.Capabilities
	wcList    *jobs.WorkingCopies
	removedID string
	prepareFn func(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error)
}

func (s *stubServerQueryPreflight) ListOperations(_ context.Context, _ jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return []jobs.OperationSpec{}, nil
}

func (s *stubServerQueryPreflight) DescribeOperation(_ context.Context, opName string, _ jobs.PreflightContext) (*jobs.OperationDescription, error) {
	return &jobs.OperationDescription{Op: opName, Kind: jobs.KindJob, Certification: "Tested", Params: map[string]any{}}, nil
}

func (s *stubServerQueryPreflight) Estimate(_ context.Context, _ jobs.EstimateRequest) (*jobs.Estimate, error) {
	return readyEstimate(map[string]any{}), nil
}

func (s *stubServerQueryPreflight) PrepareSubmission(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	if s.prepareFn != nil {
		return s.prepareFn(ctx, req)
	}
	return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindJob, Params: req.Params}, nil
}

func (s *stubServerQueryPreflight) Capabilities(_ context.Context, _ jobs.PreflightContext) (*jobs.Capabilities, error) {
	s.capsCalls++
	if s.caps != nil {
		return s.caps, nil
	}
	architecture := "x86_64"
	cpus, memory := float64(4), float64(8<<30)
	return &jobs.Capabilities{Architecture: &architecture, LogicalCpus: &cpus, MemoryBytes: &memory}, nil
}

func (s *stubServerQueryPreflight) ListWorkingCopies(_ context.Context, _ jobs.PreflightContext) (*jobs.WorkingCopies, error) {
	if s.wcList != nil {
		return s.wcList, nil
	}
	return &jobs.WorkingCopies{Mode: "auto", IdleHours: 24, MaxSizeGib: 250, Copies: []jobs.WorkingCopyView{}}, nil
}

func (s *stubServerQueryPreflight) RemoveWorkingCopy(_ context.Context, id string, _ jobs.PreflightContext) (*jobs.WorkingCopyRemoved, error) {
	s.removedID = id
	return &jobs.WorkingCopyRemoved{Removed: true}, nil
}

type staticResultSpawner struct {
	buildResult func(spec jobs.WorkerLaunchSpec) map[string]any
}

func (s *staticResultSpawner) Spawn(_ context.Context, spec jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	pr, pw := io.Pipe()
	sr, sw := io.Pipe()
	res := s.buildResult(spec)
	go func() {
		defer pw.Close()
		defer sr.Close()
		_, _ = bufio.NewReader(sr).ReadBytes('\n')
		if spec.Stderr != nil {
			_, _ = io.WriteString(spec.Stderr, "worker completed ok\n")
		}
		line, _ := json.Marshal(map[string]any{"event": "result", "result": res})
		_, _ = pw.Write(append(line, '\n'))
	}()
	return &inlineWorkerProc{stdin: sw, stdout: pr}, nil
}

type inlineWorkerProc struct {
	stdin  io.WriteCloser
	stdout io.ReadCloser
}

func (p *inlineWorkerProc) PID() int                                       { return 4242 }
func (p *inlineWorkerProc) Stdin() io.WriteCloser                          { return p.stdin }
func (p *inlineWorkerProc) Stdout() io.ReadCloser                          { return p.stdout }
func (p *inlineWorkerProc) Wait() (int, string, error)                     { return 0, "", nil }
func (p *inlineWorkerProc) Terminate(context.Context, time.Duration) error { return nil }

func TestNativeJobOutputsProvenanceFilesAndToolsParity(t *testing.T) {
	t.Parallel()
	tmp := realServerTempDir(t)
	allowedDir := filepath.Join(tmp, "genomes")
	jobsDir := filepath.Join(tmp, "jobs")
	regPath := filepath.Join(tmp, "library.json")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	outFile := filepath.Join(allowedDir, "sample1.bam.bai")
	if err := os.WriteFile(outFile, []byte("BAI-TEST-BYTES"), 0o644); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(outFile)
	if err != nil {
		t.Fatal(err)
	}
	mtimeStr := info.ModTime().UTC().Format(time.RFC3339Nano)
	sizeBytes := info.Size()

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			if spec.Request.Op == "tools/list" {
				return map[string]any{
					"schema":    "wgsextract.result/1",
					"command":   "tools list",
					"status":    "ok",
					"exit_code": 0,
					"details": map[string]any{
						"mandatory": []any{
							map[string]any{"name": "WGSExtract-cli", "path": "/env/bin/wgsextract", "version": "0.16.1"},
							map[string]any{"name": "samtools", "path": "/env/bin/samtools", "version": "1.24"},
						},
					},
					"provenance": map[string]any{"version": "0.16.1", "elapsed_s": 0.1},
				}
			}
			return map[string]any{
				"schema":    "wgsextract.result/1",
				"command":   "reads index",
				"status":    "ok",
				"exit_code": 0,
				"outputs": []any{
					map[string]any{
						"path":           outFile,
						"canonical_path": outFile,
						"kind":           "other",
						"role":           "alignment_index",
						"exists":         true,
						"size_bytes":     sizeBytes,
						"mtime":          mtimeStr,
					},
				},
				"provenance": map[string]any{
					"version":   "0.16.1",
					"elapsed_s": 0.05,
					"tools":     map[string]any{"samtools": "1.24"},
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

	libSvc := library.NewService(library.Options{
		AllowedRoots: []string{allowedDir},
		RegistryPath: regPath,
	})

	pref := &stubServerQueryPreflight{
		prepareFn: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			kind := jobs.KindJob
			if req.Op == "tools/list" {
				kind = jobs.KindQuery
			}
			return &jobs.PreparedSubmission{
				Op:     req.Op,
				Kind:   kind,
				Params: req.Params,
			}, nil
		},
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   mgr,
		NativeLibrary:      libSvc,
		PreflightEvaluator: pref,
		PreflightAllowed:   []string{allowedDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. Native GET /v1/system delegates runtime caching to the evaluator.
	resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/system", nil, headers)
	if resp.StatusCode != http.StatusOK || body["architecture"] != "x86_64" {
		t.Fatalf("GET /v1/system failed: status=%d body=%v", resp.StatusCode, body)
	}
	resp, _ = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/system", nil, headers)
	if resp.StatusCode != http.StatusOK || pref.capsCalls != 2 {
		t.Fatalf("expected evaluator on each /v1/system request (2 calls), got status=%d calls=%d", resp.StatusCode, pref.capsCalls)
	}

	resp, body = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/working-copies", nil, headers)
	if resp.StatusCode != http.StatusOK || body["mode"] != "auto" {
		t.Fatalf("GET /v1/working-copies failed: status=%d body=%v", resp.StatusCode, body)
	}
	if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "WorkingCopies", decodeJSONUseNumber(t, body)); err != nil {
		t.Fatal(err)
	}
	wcID := strings.Repeat("a", 64)
	resp, body = doJSON(t, ts.Client(), http.MethodDelete, ts.URL+"/v1/working-copies/"+wcID, nil, headers)
	if resp.StatusCode != http.StatusOK || body["removed"] != true || pref.removedID != wcID {
		t.Fatalf("DELETE /v1/working-copies/{id} failed: status=%d body=%v id=%q", resp.StatusCode, body, pref.removedID)
	}

	// 2. Native POST /api/next/tools runs tools/list via native job manager.
	resp, body = doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/tools", map[string]any{}, headers)
	if resp.StatusCode != http.StatusOK || body["status"] != "ok" || body["cliVersion"] != "0.16.1" {
		t.Fatalf("POST /api/next/tools failed: status=%d body=%v", resp.StatusCode, body)
	}

	// 3. Submit a job producing outFile, wait, then verify native /outputs, /provenance, /files download, and /logs download.
	snap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "reads/index",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": filepath.Join(allowedDir, "sample1.bam")},
	})
	if err != nil {
		t.Fatal(err)
	}
	done, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil || done.Status() != jobs.StatusSucceeded {
		t.Fatalf("job did not succeed: err=%v status=%v", err, done)
	}

	resp, body = doJSON(t, ts.Client(), http.MethodGet, fmt.Sprintf("%s/api/next/jobs/%s/outputs", ts.URL, snap.ID()), nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/jobs/{id}/outputs failed: status=%d body=%v", resp.StatusCode, body)
	}
	files, _ := body["files"].([]any)
	if len(files) != 1 {
		t.Fatalf("expected 1 output file, got %v", body)
	}
	firstFile := files[0].(map[string]any)
	receipt, _ := firstFile["receipt"].(string)
	if firstFile["name"] != "sample1.bam.bai" || firstFile["state"] != "available" || receipt == "" {
		t.Fatalf("unexpected output entry: %v", firstFile)
	}

	resp, body = doJSON(t, ts.Client(), http.MethodGet, fmt.Sprintf("%s/api/next/jobs/%s/provenance", ts.URL, snap.ID()), nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/next/jobs/{id}/provenance failed: status=%d body=%v", resp.StatusCode, body)
	}
	prov, _ := body["provenance"].(map[string]any)
	if prov == nil || prov["version"] != "0.16.1" {
		t.Fatalf("unexpected provenance payload: %v", body)
	}

	dlReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/files/jobs/%s/%s/download", ts.URL, snap.ID(), receipt), nil)
	dlReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	dlResp, err := ts.Client().Do(dlReq)
	if err != nil {
		t.Fatal(err)
	}
	dlBytes, _ := io.ReadAll(dlResp.Body)
	dlResp.Body.Close()
	if dlResp.StatusCode != http.StatusOK || string(dlBytes) != "BAI-TEST-BYTES" {
		t.Fatalf("output download failed: status=%d body=%q", dlResp.StatusCode, string(dlBytes))
	}

	logReq, _ := http.NewRequest(http.MethodGet, fmt.Sprintf("%s/api/next/files/logs/%s/download", ts.URL, snap.ID()), nil)
	logReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	logResp, err := ts.Client().Do(logReq)
	if err != nil {
		t.Fatal(err)
	}
	logBytes, _ := io.ReadAll(logResp.Body)
	logResp.Body.Close()
	if logResp.StatusCode != http.StatusOK || !strings.Contains(string(logBytes), "worker completed ok") {
		t.Fatalf("log download failed: status=%d body=%q", logResp.StatusCode, string(logBytes))
	}

	// 4. Native GET /v1/jobs?source=... validates allowed roots and returns empty list when no guided match exists.
	resp, body = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source="+outFile, nil, headers)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/jobs?source=<allowed> failed: status=%d body=%v", resp.StatusCode, body)
	}
	resp, body = doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source=/outside/secret.bam", nil, headers)
	if resp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for outside source, got status=%d body=%v", resp.StatusCode, body)
	}
}
