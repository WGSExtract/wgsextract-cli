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
	bamRec["artifact"] = map[string]any{"samples": []string{"Ada"}}

	multiBAMPath, multiBAMRec := writeTrackedFile("multi.bam", buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg1\tSM:Ada\n@RG\tID:rg2\tSM:Bob\n"))
	multiBAMRec["kind"] = "bam"
	multiBAMRec["artifact"] = map[string]any{"samples": []string{"Ada", "Bob"}}

	fq1Path, fq1Rec := writeTrackedFile("ada_R1.fastq.gz", []byte("fastq-r1-bytes"))
	fq1Rec["kind"] = "fastq"
	fq2Path, fq2Rec := writeTrackedFile("ada_R2.fastq.gz", []byte("fastq-r2-bytes"))
	fq2Rec["kind"] = "fastq"

	vcfPath, vcfRec := writeTrackedFile("ada.vcf.gz", []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"))
	vcfRec["kind"] = "vcf"

	var mu sync.Mutex
	resultsByTag := map[string]map[string]any{
		"bam_info": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
			"inputs": []any{bamRec},
			"details": map[string]any{
				"file_origin": map[string]any{
					"lab": "BGI", "lab_source": "header", "machine": "MGI DNB T7 v2x",
				},
			},
			"metrics": map[string]any{"sequencer": "MGI DNB T7 v2x"},
		},
		"bam_cov_chrom": {
			"schema": "wgsextract.result/1", "command": "qc coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 28.0},
		},
		"bam_cov_region": {
			"schema": "wgsextract.result/1", "command": "qc coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 30.0},
		},
		"bam_cov_whole": {
			"schema": "wgsextract.result/1", "command": "qc coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 32.5, "sequencer": "MGI DNB T7 v2x"},
		},
		"bam_cov_sample": {
			"schema": "wgsextract.result/1", "command": "qc coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{bamRec},
			"metrics": map[string]any{"ard_mapped": 31.0},
		},
		"multi_bam_info": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
			"inputs":  []any{multiBAMRec},
			"details": map[string]any{"file_origin": map[string]any{"sample_id": "Ada, Bob"}},
		},
		"multi_bam_cov": {
			"schema": "wgsextract.result/1", "command": "qc coverage", "status": "ok", "exit_code": 0,
			"inputs":  []any{multiBAMRec},
			"metrics": map[string]any{"ard_mapped": 25.0},
		},
		"fastq_info": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
			"inputs": []any{fq1Rec, fq2Rec},
			"details": map[string]any{
				"file_origin": map[string]any{"machine": "Illumina Novaseq 6000", "platform": "Illumina"},
			},
		},
		"vcf_info": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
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

	var clockMu sync.Mutex
	curTime := time.Now().UTC().Truncate(time.Second)
	advanceClock := func(d time.Duration) {
		clockMu.Lock()
		curTime = curTime.Add(d)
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

	submitAndWait := func(op string, params map[string]any) string {
		t.Helper()
		advanceClock(2 * time.Second)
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

	// 1. Chrom-scoped coverage receipt ALONE must be excluded.
	_ = submitAndWait("qc/coverage", map[string]any{"input": bamPath, "chrom": "chr1", "_tag": "bam_cov_chrom"})
	if got := queryOps(bamPath); got["qc/coverage"] != "" {
		t.Fatalf("expected chrom-scoped coverage receipt alone to be excluded, got %v", got)
	}

	// 2. Whole-file coverage receipt is accepted, AND remains selected even after a NEWER region-scoped receipt finishes.
	infoID := submitAndWait("inspect", map[string]any{"input": bamPath, "detailed": false, "cache": false, "_tag": "bam_info"})
	covID := submitAndWait("qc/coverage", map[string]any{"input": bamPath, "_tag": "bam_cov_whole"})
	_ = submitAndWait("qc/coverage", map[string]any{"input": bamPath, "region": "chr1:1-1000", "_tag": "bam_cov_region"})

	bamOps := queryOps(bamPath)
	if bamOps["inspect"] != infoID {
		t.Fatalf("expected inspect=%s, got %v", infoID, bamOps)
	}
	if bamOps["qc/coverage"] != covID {
		t.Fatalf("expected whole-file qc/coverage=%s despite newer region run, got %v", covID, bamOps)
	}

	// 2b. Newer whole-file quick coverage receipt is also accepted.
	sampleID := submitAndWait("qc/coverage", map[string]any{"input": bamPath, "quick": true, "_tag": "bam_cov_sample"})
	bamOpsQuick := queryOps(bamPath)
	if bamOpsQuick["qc/coverage"] != sampleID {
		t.Fatalf("expected quick qc/coverage=%s, got %v", sampleID, bamOpsQuick)
	}

	// 3. Multi-sample BAM: coverage receipt is rejected by single-sample alignment guard, while inspect succeeds.
	multiInfoID := submitAndWait("inspect", map[string]any{"input": multiBAMPath, "_tag": "multi_bam_info"})
	_ = submitAndWait("qc/coverage", map[string]any{"input": multiBAMPath, "_tag": "multi_bam_cov"})
	multiOps := queryOps(multiBAMPath)
	if multiOps["inspect"] != multiInfoID {
		t.Fatalf("expected multi-sample BAM inspect=%s, got %v", multiInfoID, multiOps)
	}
	if multiOps["qc/coverage"] != "" {
		t.Fatalf("expected multi-sample BAM coverage receipt to be excluded, got %v", multiOps)
	}

	// 4. Paired FASTQ: matches both R1 and sibling R2 while both are intact; replacing or removing R2 invalidates R1 too.
	fqID := submitAndWait("inspect", map[string]any{"input": fq1Path, "_tag": "fastq_info"})
	if got := queryOps(fq1Path); got["inspect"] != fqID {
		t.Fatalf("expected inspect=%s for R1, got %v", fqID, got)
	}
	if got := queryOps(fq2Path); got["inspect"] != fqID {
		t.Fatalf("expected inspect=%s for sibling R2, got %v", fqID, got)
	}
	if err := os.WriteFile(fq2Path, []byte("fastq-r2-replaced-bytes"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := queryOps(fq1Path); len(got) != 0 {
		t.Fatalf("expected replacing R2 to invalidate lookup by unchanged R1, got %v", got)
	}
	if err := os.Remove(fq2Path); err != nil {
		t.Fatal(err)
	}
	if got := queryOps(fq1Path); len(got) != 0 {
		t.Fatalf("expected removing R2 to invalidate lookup by unchanged R1, got %v", got)
	}

	// 5. Multi-sample VCF matches inspect without requiring vcf_multisample=false.
	vcfID := submitAndWait("inspect", map[string]any{"input": vcfPath, "_tag": "vcf_info"})
	if got := queryOps(vcfPath); got["inspect"] != vcfID {
		t.Fatalf("expected inspect=%s, got %v", vcfID, got)
	}

	// 6. Modifying the BAM invalidates the verified fingerprint so stale inspection receipts are omitted.
	if err := os.WriteFile(bamPath, buildMinimalBAMBytes(t, "@HD\tVN:1.6\n@RG\tID:rg2\tSM:Modified\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := queryOps(bamPath); len(got) != 0 {
		t.Fatalf("expected modified BAM to return no verified inspection receipts, got %v", got)
	}
}

func TestGuidedSourceLookupFileDetailQCOperationsFingerprintVerified(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	writeTrackedFile := func(name string, data []byte) (string, map[string]any, time.Time) {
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
		}, st.ModTime()
	}

	fq1Orig := []byte("r1-fastq-bytes")
	fq2Orig := []byte("r2-fastq-bytes")
	fastqcHTMLOrig := []byte("<html>fastqc</html>")
	vcfStatsOrig := []byte("SN\t0\tnumber of records:\t100\n")
	cfastaOrig := []byte(">chr1\nACGT\n")

	fq1Path, fq1Rec, _ := writeTrackedFile("sample_R1.fastq.gz", fq1Orig)
	fq1Rec["kind"] = "fastq"
	fq2Path, fq2Rec, fq2Mtime := writeTrackedFile("sample_R2.fastq.gz", fq2Orig)
	fq2Rec["kind"] = "fastq"
	fastqcHTMLPath, fastqcHTMLRec, fastqcHTMLMtime := writeTrackedFile("sample_R1_fastqc.html", fastqcHTMLOrig)

	vcfPath, vcfRec, _ := writeTrackedFile("sample.vcf.gz", []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"))
	vcfRec["kind"] = "vcf"
	vcfStatsPath, vcfStatsRec, vcfStatsMtime := writeTrackedFile("sample.vcf.stats.txt", vcfStatsOrig)

	cfastaPath, cfastaRec, cfastaMtime := writeTrackedFile("sample.cfa.gz", cfastaOrig)
	cfastaRec["kind"] = "cfasta"
	cfastaHTMLPath, cfastaHTMLRec, cfastaHTMLMtime := writeTrackedFile("sample_cfasta_info.html", []byte("<html>cfasta</html>"))

	var mu sync.Mutex
	resultsByTag := map[string]map[string]any{
		"fastqc_paired": {
			"schema": "wgsextract.result/1", "command": "qc fastqc", "status": "ok", "exit_code": 0,
			"inputs":  []any{fq1Rec, fq2Rec},
			"outputs": []any{fastqcHTMLRec},
			"metrics": map[string]any{
				"total_sequences":    1250000,
				"modules_pass":       9,
				"modules_warn":       2,
				"modules_fail":       0,
				"r2_total_sequences": 980000,
				"r2_modules_pass":    10,
				"r2_modules_warn":    1,
				"r2_modules_fail":    0,
			},
		},
		"qc_vcf": {
			"schema": "wgsextract.result/1", "command": "qc vcf", "status": "ok", "exit_code": 0,
			"inputs":  []any{vcfRec},
			"outputs": []any{vcfStatsRec},
			"metrics": map[string]any{"samples": 2, "records": 100, "snps": 80, "indels": 20, "ts_tv": 0.0},
		},
		"qc_vcf_extra": {
			"schema": "wgsextract.result/1", "command": "qc vcf", "status": "ok", "exit_code": 0,
			"inputs":  []any{vcfRec},
			"outputs": []any{vcfStatsRec},
			"metrics": map[string]any{"samples": 2, "records": 200},
		},
		"raw_info_fast": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
			"inputs":  []any{cfastaRec},
			"outputs": []any{},
			"details": map[string]any{"build": "GRCh38", "index_state": "indexed"},
			"metrics": map[string]any{"contig_count": 25, "total_bases": 3088269832, "build": "GRCh38"},
		},
		"raw_info_detailed": {
			"schema": "wgsextract.result/1", "command": "inspect", "status": "ok", "exit_code": 0,
			"inputs":  []any{cfastaRec},
			"outputs": []any{cfastaHTMLRec},
			"details": map[string]any{"build": "GRCh38", "index_state": "indexed"},
			"metrics": map[string]any{"contig_count": 25, "total_bases": 3088269832, "build": "GRCh38"},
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

	var clockMu sync.Mutex
	curTime := time.Now().UTC().Truncate(time.Second)
	advanceClock := func(d time.Duration) {
		clockMu.Lock()
		curTime = curTime.Add(d)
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

	submitAndWait := func(op string, params map[string]any) string {
		t.Helper()
		advanceClock(2 * time.Second)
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

	overwriteSameLenAndMtime := func(path string, orig []byte, replacement []byte, mtime time.Time) {
		t.Helper()
		if len(orig) != len(replacement) {
			t.Fatalf("test bug: expected same length (%d != %d)", len(orig), len(replacement))
		}
		if err := os.WriteFile(path, replacement, 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, mtime, mtime); err != nil {
			t.Fatal(err)
		}
	}

	// 1. Paired qc/fastqc matches both R1 and R2; replacing R2 with different same-length bytes
	//    and restored mtime invalidates unchanged R1 via genuine WGSEFP1 content-fingerprint verification.
	fastqcID := submitAndWait("qc/fastqc", map[string]any{"input": fq1Path, "r2": fq2Path, "_tag": "fastqc_paired"})
	if got := queryOps(fq1Path); got["qc/fastqc"] != fastqcID {
		t.Fatalf("expected qc/fastqc=%s for R1, got %v", fastqcID, got)
	}
	if got := queryOps(fq2Path); got["qc/fastqc"] != fastqcID {
		t.Fatalf("expected qc/fastqc=%s for R2, got %v", fastqcID, got)
	}
	// Also verify r1/r2 param shape works.
	fastqcR1ID := submitAndWait("qc/fastqc", map[string]any{"r1": fq1Path, "r2": fq2Path, "_tag": "fastqc_paired"})
	if got := queryOps(fq2Path); got["qc/fastqc"] != fastqcR1ID {
		t.Fatalf("expected qc/fastqc (r1/r2)=%s for R2, got %v", fastqcR1ID, got)
	}
	overwriteSameLenAndMtime(fq2Path, fq2Orig, []byte("R2-FASTQ-BYTES"), fq2Mtime)
	if got := queryOps(fq1Path); got["qc/fastqc"] != "" {
		t.Fatalf("expected same-length/same-mtime R2 byte change to invalidate unchanged R1 via WGSEFP1, got %v", got)
	}
	// Restore R2 to verify receipt returns, then tamper output with same-length bytes + restored mtime.
	overwriteSameLenAndMtime(fq2Path, fq2Orig, fq2Orig, fq2Mtime)
	if got := queryOps(fq1Path); got["qc/fastqc"] != fastqcR1ID {
		t.Fatalf("expected restored R2 to match qc/fastqc=%s, got %v", fastqcR1ID, got)
	}
	overwriteSameLenAndMtime(fastqcHTMLPath, fastqcHTMLOrig, []byte("<html>TAMPER</html>"), fastqcHTMLMtime)
	if got := queryOps(fq1Path); got["qc/fastqc"] != "" {
		t.Fatalf("expected same-length/same-mtime FastQC output change to invalidate lookup via WGSEFP1, got %v", got)
	}

	// 2. qc/vcf matches vcf_input and input on multi-sample VCFs, excludes extra_vcf runs, and rejects tampered outputs/inputs.
	vcfQcID := submitAndWait("qc/vcf", map[string]any{"vcf_input": vcfPath, "engine": "bcftools", "_tag": "qc_vcf"})
	_ = submitAndWait("qc/vcf", map[string]any{"vcf_input": vcfPath, "engine": "variantqc", "extra_vcf": []string{"/other.vcf.gz"}, "_tag": "qc_vcf_extra"})
	if got := queryOps(vcfPath); got["qc/vcf"] != vcfQcID {
		t.Fatalf("expected qc/vcf=%s (ignoring extra_vcf run), got %v", vcfQcID, got)
	}
	vcfQcInputID := submitAndWait("qc/vcf", map[string]any{"input": vcfPath, "engine": "bcftools", "_tag": "qc_vcf"})
	if got := queryOps(vcfPath); got["qc/vcf"] != vcfQcInputID {
		t.Fatalf("expected qc/vcf (input param)=%s, got %v", vcfQcInputID, got)
	}
	overwriteSameLenAndMtime(vcfStatsPath, vcfStatsOrig, []byte("SN\t0\tnumber of records:\t999\n"), vcfStatsMtime)
	if got := queryOps(vcfPath); got["qc/vcf"] != "" {
		t.Fatalf("expected same-length/same-mtime qc/vcf output change to invalidate lookup via WGSEFP1, got %v", got)
	}

	// 3. Outputless inspect (detailed: false) on cFASTA succeeds; detailed inspect verifies its HTML output; modifying cFASTA invalidates both.
	rawFastID := submitAndWait("inspect", map[string]any{"input": cfastaPath, "detailed": false, "_tag": "raw_info_fast"})
	if got := queryOps(cfastaPath); got["inspect"] != rawFastID {
		t.Fatalf("expected outputless inspect=%s, got %v", rawFastID, got)
	}
	rawDetailedID := submitAndWait("inspect", map[string]any{"input": cfastaPath, "detailed": true, "_tag": "raw_info_detailed"})
	if got := queryOps(cfastaPath); got["inspect"] != rawDetailedID {
		t.Fatalf("expected detailed inspect=%s, got %v", rawDetailedID, got)
	}
	overwriteSameLenAndMtime(cfastaHTMLPath, []byte("<html>cfasta</html>"), []byte("<html>TAMPER</html>"), cfastaHTMLMtime)
	if got := queryOps(cfastaPath); got["inspect"] != rawFastID {
		t.Fatalf("expected same-length/same-mtime detailed HTML tamper to fall back to intact outputless inspect=%s, got %v", rawFastID, got)
	}
	overwriteSameLenAndMtime(cfastaPath, cfastaOrig, []byte(">chr1\nTTTT\n"), cfastaMtime)
	if got := queryOps(cfastaPath); got["inspect"] != "" {
		t.Fatalf("expected same-length/same-mtime cFASTA byte change to invalidate all inspect receipts via WGSEFP1, got %v", got)
	}
}
