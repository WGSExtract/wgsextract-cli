package server

import (
	"context"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestGuidedSourceLookupInspectionOperationsFingerprintVerified(t *testing.T) {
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

	bamPath, bamRec := writeTrackedFile("ada.bam", buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg1\tSM:Ada\tCN:BGI\n"))
	bamRec["kind"] = "bam"

	fq1Path, fq1Rec := writeTrackedFile("ada_R1.fastq.gz", []byte("fastq-r1-bytes"))
	fq1Rec["kind"] = "fastq"
	fq2Path, fq2Rec := writeTrackedFile("ada_R2.fastq.gz", []byte("fastq-r2-bytes"))
	fq2Rec["kind"] = "fastq"

	vcfPath, vcfRec := writeTrackedFile("ada.vcf.gz", []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"))
	vcfRec["kind"] = "vcf"

	var mu sync.Mutex
	resultsByTag := map[string]map[string]any{
		"bam_info": {
			"schema": "wgsextract.result/1", "command": "info", "status": "ok", "exit_code": 0,
			"inputs": []any{bamRec},
			"details": map[string]any{
				"file_origin": map[string]any{
					"lab": "BGI", "lab_source": "header", "machine": "MGI DNB T7 v2x",
				},
			},
			"metrics": map[string]any{"sequencer": "MGI DNB T7 v2x"},
		},
		"bam_cov_region": {
			"schema": "wgsextract.result/1", "command": "info calculate-coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 30.0},
		},
		"bam_cov_whole": {
			"schema": "wgsextract.result/1", "command": "info calculate-coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 32.5, "sequencer": "MGI DNB T7 v2x"},
		},
		"bam_cov_sample": {
			"schema": "wgsextract.result/1", "command": "info coverage-sample", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 31.0},
		},
		"fastq_info": {
			"schema": "wgsextract.result/1", "command": "fastq info", "status": "ok", "exit_code": 0,
			"inputs": []any{fq1Rec, fq2Rec},
			"details": map[string]any{
				"file_origin": map[string]any{"machine": "Illumina Novaseq 6000", "platform": "Illumina"},
			},
		},
		"vcf_info": {
			"schema": "wgsextract.result/1", "command": "vcf info", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec},
			"details": map[string]any{
				"file_origin": map[string]any{"caller": "DRAGEN 4.2.4", "sample_count": 2},
			},
			"metrics": map[string]any{"samples": 2},
		},
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			tag, _ := spec.Request.Params["_tag"].(string)
			mu.Lock()
			defer mu.Unlock()
			return resultsByTag[tag]
		},
	}

	mgr, err := jobs.NewManager(jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs"),
		Allowed: []string{allowedDir},
		MaxJobs: 4,
		Spawner: spawner,
	})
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

	submitAndWait := func(op string, params map[string]any) string {
		t.Helper()
		j, err := mgr.Submit(jobs.SubmitRequest{Op: op, Kind: jobs.KindJob, Params: params})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := mgr.Wait(context.Background(), j.ID(), 5*time.Second); err != nil {
			t.Fatal(err)
		}
		return j.ID()
	}

	queryOps := func(src string) map[string]string {
		t.Helper()
		resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source="+url.QueryEscape(src), nil, headers)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/jobs?source=%s failed: status=%d body=%v", src, resp.StatusCode, body)
		}
		rawJobs, _ := body["jobs"].([]any)
		out := make(map[string]string, len(rawJobs))
		for _, item := range rawJobs {
			if m, ok := item.(map[string]any); ok {
				op, _ := m["op"].(string)
				id, _ := m["id"].(string)
				out[op] = id
			}
		}
		return out
	}

	infoID := submitAndWait("info", map[string]any{"input": bamPath, "detailed": false, "_tag": "bam_info"})
	_ = submitAndWait("info/calculate-coverage", map[string]any{"input": bamPath, "region": "chr1", "_tag": "bam_cov_region"})
	covID := submitAndWait("info/calculate-coverage", map[string]any{"input": bamPath, "_tag": "bam_cov_whole"})
	sampleID := submitAndWait("info/coverage-sample", map[string]any{"input": bamPath, "_tag": "bam_cov_sample"})
	fqID := submitAndWait("fastq/info", map[string]any{"input": fq1Path, "_tag": "fastq_info"})
	vcfID := submitAndWait("vcf/info", map[string]any{"vcf_input": vcfPath, "_tag": "vcf_info"})

	// BAM returns info, whole-file calculate-coverage (not region-only), and coverage-sample.
	bamOps := queryOps(bamPath)
	if bamOps["info"] != infoID {
		t.Fatalf("expected info=%s, got %v", infoID, bamOps)
	}
	if bamOps["info/calculate-coverage"] != covID {
		t.Fatalf("expected whole-file calculate-coverage=%s, got %v", covID, bamOps)
	}
	if bamOps["info/coverage-sample"] != sampleID {
		t.Fatalf("expected coverage-sample=%s, got %v", sampleID, bamOps)
	}

	// FASTQ matches both R1 (param input) and sibling R2 (verified in result.inputs).
	if got := queryOps(fq1Path); got["fastq/info"] != fqID {
		t.Fatalf("expected fastq/info=%s for R1, got %v", fqID, got)
	}
	if got := queryOps(fq2Path); got["fastq/info"] != fqID {
		t.Fatalf("expected fastq/info=%s for sibling R2, got %v", fqID, got)
	}

	// VCF matches vcf/info even on a multi-sample VCF without vcf_multisample=false.
	if got := queryOps(vcfPath); got["vcf/info"] != vcfID {
		t.Fatalf("expected vcf/info=%s, got %v", vcfID, got)
	}

	// Modifying the BAM invalidates the verified fingerprint so stale inspection receipts are omitted.
	if err := os.WriteFile(bamPath, buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg2\tSM:Modified\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := queryOps(bamPath); len(got) != 0 {
		t.Fatalf("expected modified BAM to return no verified inspection receipts, got %v", got)
	}
}
