package server

import (
	"context"
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

// The daemon pins each saved file and Python opens it, so both must name the
// file the same way. On ReFS their Windows file IDs differ in width (#2995).
func TestSavedResultsOpenThroughRealPythonLookup(t *testing.T) {
	t.Parallel()

	pythonBin := os.Getenv("WGSE_PYTHON")
	if pythonBin == "" {
		if found, err := testruntime.Python(t, "python3", "python"); err == nil {
			pythonBin = found
		}
	}
	if pythonBin == "" {
		t.Skip("python interpreter unavailable")
	}
	src, err := filepath.Abs(filepath.Join("..", "..", "..", "src"))
	if err != nil {
		t.Fatal(err)
	}

	base := realServerTempDir(t)
	allowedDir := filepath.Join(base, "allowed")
	jobsDir := filepath.Join(base, "jobs")
	for _, dir := range []string{allowedDir, jobsDir} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	record := func(name, role, kind, content string) map[string]any {
		t.Helper()
		path := filepath.Join(allowedDir, name)
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		return map[string]any{
			"path": path, "canonical_path": path, "role": role, "kind": kind, "exists": true,
			"size_bytes": info.Size(), "mtime": info.ModTime().UTC().Format(time.RFC3339Nano),
			"fingerprint": testWGSEFP1(t, []byte(content)),
		}
	}
	writeJob := func(id, op string, params, result map[string]any) {
		t.Helper()
		result["schema"], result["command"], result["status"], result["exit_code"] = "wgsextract.result/1", op, "ok", 0
		raw, err := json.Marshal(map[string]any{
			"schema": jobs.RecordSchema, "id": id, "op": op, "kind": "job", "params": params,
			"status": "succeeded", "created": "2026-04-12T00:00:00+00:00", "finished": "2026-04-12T00:00:01+00:00",
			"result": result,
		})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(jobsDir, id+".json"), raw, 0o600); err != nil {
			t.Fatal(err)
		}
	}

	const (
		reportJob   = "aaaaaaaa-2995-4222-8333-444444444444"
		variantsJob = "bbbbbbbb-2995-4222-8333-444444444444"
		coverageJob = "cccccccc-2995-4222-8333-444444444444"
	)
	report := record("sample_personal_report.json", "report_json", "json",
		`{"schema":"wgsextract.report/1","generated":"2026-01-01T00:00:00Z","sample":"Synthetic","sections":{}}`)
	writeJob(reportJob, "report/make", map[string]any{}, map[string]any{"outputs": []any{report}})
	writeJob(variantsJob, "vcf/export", map[string]any{}, map[string]any{"outputs": []any{
		record("sample_variants.tsv", "variant_table", "tsv", "chrom\tpos\tgene\nchr1\t100\tBRCA1\n"),
	}})
	bam := record("sample.bam", "input", "bam", "synthetic alignment bytes")
	writeJob(coverageJob, "qc/coverage", map[string]any{"input": bam["path"], "bins": true}, map[string]any{
		"inputs": []any{bam},
		"outputs": []any{record("sample_bins.tsv", "coverage_bins", "tsv",
			"Seq Name\tModel Len\tModel N Len\tDepth 0 fraction\tDepth 1-3 fraction\tDepth 4-7 fraction\tDepth 8+ fraction\n"+
				"chr1\t1000\t100\t0.1\t0.2\t0.3\t0.4\n")},
		"metrics": map[string]any{"ard_mapped": 28.5, "reads_mapped_pct": 99.2},
		"details": map[string]any{"chromosomes": []any{}},
	})

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	evaluator := &jobs.PythonPreflightEvaluator{
		Executable: pythonBin,
		Env:        append(os.Environ(), "PYTHONPATH="+src),
		Timeout:    60 * time.Second,
	}
	defer evaluator.Close()
	_, client, desktopBase, _, _ := setupP4S4ServerWithRemote(t, Config{
		NativeJobManager:   mgr,
		PreflightEvaluator: evaluator,
		PreflightAllowed:   []string{allowedDir},
	})
	get := func(job, view string) (int, string) {
		t.Helper()
		resp, body := doJSONString(t, client, http.MethodGet, desktopBase+"/v1/jobs/"+job+"/"+view, nil,
			map[string]string{auth.APITokenHeader: testDesktopToken})
		return resp.StatusCode, body
	}

	for _, tc := range []struct{ job, view, want string }{
		{reportJob, "report", "Synthetic"},
		{variantsJob, "variants", "BRCA1"},
		{coverageJob, "coverage", `"fractions"`},
	} {
		if status, body := get(tc.job, tc.view); status != http.StatusOK || !strings.Contains(body, tc.want) {
			t.Errorf("unchanged saved %s did not open: %d %s", tc.view, status, body)
		}
	}

	// A real edit after the job finished must still be refused.
	path := report["path"].(string)
	later := time.Now().Add(time.Hour)
	if err := os.Chtimes(path, later, later); err != nil {
		t.Fatal(err)
	}
	if status, body := get(reportJob, "report"); status != http.StatusConflict || !strings.Contains(body, "file_changed") {
		t.Errorf("edited report = %d %s, want 409 file_changed", status, body)
	}
}

func TestPythonArtifactIdentityIsExactOrAbsent(t *testing.T) {
	for _, tc := range []struct {
		meta confined.FileMeta
		want string
	}{
		{confined.FileMeta{Dev: 14007595053694415887, Ino: 6917529058041800944, Ino128: "34628818270977928999206914", Size: 7, MtimeNs: 9},
			`{"dev":14007595053694415887,"ino":34628818270977928999206914,"size":7,"mtime_ns":9}`},
		{confined.FileMeta{Dev: 1, Ino: 9223372036854775809, Size: 7, MtimeNs: 9}, `{"dev":1,"ino":9223372036854775809,"size":7,"mtime_ns":9}`},
		{confined.FileMeta{Dev: 1, Ino: 42, Ino128Unavailable: true, Size: 7, MtimeNs: 9}, `null`},
	} {
		raw, err := json.Marshal(metaToIdentity(tc.meta).pythonArtifactIdentity())
		if err != nil {
			t.Fatal(err)
		}
		if string(raw) != tc.want {
			t.Errorf("pin = %s, want %s", raw, tc.want)
		}
	}

	first := metaToIdentity(confined.FileMeta{Dev: 1, Ino: 7, Ino128: "18446744073709551623", IsRegular: true})
	second := first
	second.Ino128 = "36893488147419103239"
	if !fileIdentityEqual(first, first) || fileIdentityEqual(first, second) {
		t.Error("two ReFS files sharing a 64-bit index must differ")
	}
}

func TestETagsNameTheCompleteFileID(t *testing.T) {
	first := FileIdentity{Dev: 1, Ino: 7, Ino128: "18446744073709551623", Size: 3, MtimeNs: 4, CtimeNs: 5}
	second := first
	second.Ino128 = "36893488147419103239"
	if fileIdentityHexETag(first) == fileIdentityHexETag(second) || fileIdentityBase64ETag(first) == fileIdentityBase64ETag(second) {
		t.Error("two ReFS files sharing a 64-bit index have one ETag")
	}
}
