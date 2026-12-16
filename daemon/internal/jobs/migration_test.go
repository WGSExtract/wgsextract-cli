package jobs

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func findRepoPythonForMigrationTest(t *testing.T) string {
	t.Helper()
	var candidates []string
	if envPy := strings.TrimSpace(os.Getenv("WGSE_PYTHON")); envPy != "" {
		candidates = append(candidates, envPy)
	}
	candidates = append(candidates,
		filepath.Join("..", "..", "..", ".pixi", "envs", "dev", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "dev", "python.exe"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "python.exe"),
		"python3",
		"python",
	)
	for _, cand := range candidates {
		abs := cand
		if strings.ContainsAny(cand, `/\`) {
			var err error
			abs, err = filepath.Abs(cand)
			if err != nil {
				continue
			}
			if _, err := os.Stat(abs); err != nil {
				continue
			}
		}
		cmd := exec.Command(abs, "-c", "import wgsextract_cli.core.command_migration")
		if err := cmd.Run(); err == nil {
			return abs
		}
	}
	t.Skip("wgsextract_cli Python environment not available on PATH or .pixi")
	return ""
}

func legacyCoverageJobRecord(jobID, op, command, bamPath string, meanDepth, mappedPct float64) map[string]any {
	return map[string]any{
		"schema":   RecordSchema,
		"id":       jobID,
		"op":       op,
		"kind":     "job",
		"params":   map[string]any{"input": bamPath, "outdir": filepath.Dir(bamPath)},
		"status":   "succeeded",
		"created":  "2026-03-01T10:00:00+00:00",
		"finished": "2026-03-01T10:01:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   command,
			"status":    "ok",
			"exit_code": 0,
			"inputs": []map[string]any{
				{
					"role":        "input",
					"kind":        "bam",
					"path":        bamPath,
					"exists":      true,
					"size_bytes":  1234567,
					"mtime":       "2026-03-01T09:00:00+00:00",
					"fingerprint": "wgse-fp1:" + strings.Repeat("a", 64),
				},
			},
			"outputs": []any{},
			"metrics": map[string]any{
				"ard_mapped":       meanDepth,
				"reads_mapped_pct": mappedPct,
				"avg_read_len":     150.0,
				"is_paired":        true,
			},
			"details": map[string]any{
				"chromosomes": []map[string]any{
					{
						"Seq Name":         "chr1",
						"Map ARD":          meanDepth,
						"# Segs Map":       100000,
						"Breadth Coverage": "98.5%",
					},
				},
			},
			"warnings":  []any{},
			"resources": []any{},
			"provenance": map[string]any{
				"version":  "0.15.0",
				"finished": "2026-03-01T10:01:00+00:00",
				"params":   map[string]any{"input": bamPath},
			},
		},
	}
}

func writeJSONFixture(t *testing.T, path string, doc any) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatalf("mkdir %s: %v", filepath.Dir(path), err)
	}
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		t.Fatalf("marshal %s: %v", path, err)
	}
	if err := os.WriteFile(path, append(raw, '\n'), 0o600); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

func TestResolveMigrationStateDir(t *testing.T) {
	if got := ResolveMigrationStateDir("/ws/server/jobs", "/ws", "/sup"); got != filepath.FromSlash("/ws/server") {
		t.Fatalf("expected /ws/server, got %q", got)
	}
	if got := ResolveMigrationStateDir("/custom/state/jobs", "", ""); got != filepath.FromSlash("/custom/state") {
		t.Fatalf("expected /custom/state, got %q", got)
	}
	if got := ResolveMigrationStateDir("/custom/my-jobs", "/ws", ""); got != filepath.FromSlash("/ws/server") {
		t.Fatalf("expected /ws/server, got %q", got)
	}
	if got := ResolveMigrationStateDir("/custom/my-jobs", "", ""); got != filepath.FromSlash("/custom") {
		t.Fatalf("expected /custom, got %q", got)
	}
}

func TestEnsureStartupMigrationRewritesLegacyJobsBeforeNewManager(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	cfgPath := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("# isolated test config\n"), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	bamPath := filepath.Join(ws, "sample.bam")
	vcfPath := filepath.Join(ws, "sample.vcf.gz")

	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", "info/coverage-sample", "info coverage-sample", bamPath, 31.4, 99.1))
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100001-cov002.json"),
		legacyCoverageJobRecord("20260301-100001-cov002", "info/calculate-coverage", "info calculate-coverage", bamPath, 32.8, 99.4))
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100002-sex001.json"), map[string]any{
		"schema":  RecordSchema,
		"id":      "20260301-100002-sex001",
		"op":      "sample/detect-sex",
		"kind":    "job",
		"params":  map[string]any{"input": bamPath},
		"status":  "succeeded",
		"created": "2026-03-01T10:02:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   "sample detect-sex",
			"status":    "ok",
			"exit_code": 0,
			"inputs":    []any{},
			"outputs":   []any{},
			"metrics":   map[string]any{},
			"warnings":  []any{},
			"resources": []any{},
		},
	})
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100003-vcf001.json"), map[string]any{
		"schema":  RecordSchema,
		"id":      "20260301-100003-vcf001",
		"op":      "vcf/info",
		"kind":    "job",
		"params":  map[string]any{"vcf_input": vcfPath, "outdir": ws},
		"status":  "succeeded",
		"created": "2026-03-01T10:03:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   "vcf info",
			"status":    "ok",
			"exit_code": 0,
			"inputs":    []any{},
			"outputs":   []any{},
			"metrics":   map[string]any{},
			"warnings":  []any{},
			"resources": []any{},
		},
	})

	// 1. First startup migrates all legacy records on disk before NewManager loads them.
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration failed: %v", err)
	}
	if !out.RanPython {
		t.Fatalf("expected first startup to invoke Python migration, got %+v", out)
	}
	expectedStateDir := filepath.Join(ws, "server")
	if out.StateDir != expectedStateDir {
		t.Fatalf("expected state dir %q, got %q", expectedStateDir, out.StateDir)
	}
	markerPath := filepath.Join(expectedStateDir, MigrationMarkerFilename)
	if _, serr := os.Stat(markerPath); serr != nil {
		t.Fatalf("expected migration marker at %s: %v", markerPath, serr)
	}

	// 2. jobs.NewManager immediately sees migrated qc/coverage, library/facts/detect-sex, and inspect records!
	mgr, err := NewManager(ManagerOptions{
		JobsDir:    jobsDir,
		ConfigPath: cfgPath,
		Allowed:    []string{ws},
	})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	summaries := mgr.Summaries("")
	if len(summaries) != 4 {
		t.Fatalf("expected 4 jobs loaded, got %d", len(summaries))
	}
	byID := make(map[string]JobSummary, len(summaries))
	for _, s := range summaries {
		byID[s.ID] = s
	}

	covSummaries := mgr.WholeFileCoverageSummaries([]string{"20260301-100000-cov001", "20260301-100001-cov002"})
	if len(covSummaries) != 2 {
		t.Fatalf("expected Manager coverage index to expose both migrated qc/coverage jobs, got %+v", covSummaries)
	}
	if s1 := covSummaries["20260301-100000-cov001"]; !s1.Sampled || s1.MeanDepth == nil || *s1.MeanDepth != 31.4 || s1.MappedPct == nil || *s1.MappedPct != 99.1 {
		t.Fatalf("unexpected Manager coverage summary for cov001: %+v", s1)
	}
	if s2 := covSummaries["20260301-100001-cov002"]; s2.Sampled || s2.MeanDepth == nil || *s2.MeanDepth != 32.8 || s2.MappedPct == nil || *s2.MappedPct != 99.4 {
		t.Fatalf("unexpected Manager coverage summary for cov002: %+v", s2)
	}

	cov1Rec, err := ReadRecord(filepath.Join(jobsDir, "20260301-100000-cov001.json"))
	if err != nil {
		t.Fatalf("ReadRecord cov001: %v", err)
	}
	if cov1Rec.Op != CoverageOp {
		t.Fatalf("cov001 op = %q, want %q", cov1Rec.Op, CoverageOp)
	}
	if quick, _ := cov1Rec.Params["quick"].(bool); !quick {
		t.Fatalf("cov001 expected params.quick=true, got %#v", cov1Rec.Params["quick"])
	}
	if cmd, _ := cov1Rec.Result["command"].(string); cmd != "qc coverage" {
		t.Fatalf("cov001 result.command = %q, want %q", cmd, "qc coverage")
	}
	receipt1 := ExtractCoverageReceipt(cov1Rec, 0, false)
	if receipt1 == nil || !receipt1.Summary.Sampled || receipt1.Summary.MeanDepth == nil || *receipt1.Summary.MeanDepth != 31.4 {
		t.Fatalf("cov001 unexpected coverage receipt: %+v", receipt1)
	}
	if receipt1.Summary.MappedPct == nil || *receipt1.Summary.MappedPct != 99.1 {
		t.Fatalf("cov001 unexpected mapped_pct: %+v", receipt1.Summary.MappedPct)
	}

	cov2Rec, err := ReadRecord(filepath.Join(jobsDir, "20260301-100001-cov002.json"))
	if err != nil {
		t.Fatalf("ReadRecord cov002: %v", err)
	}
	if cov2Rec.Op != CoverageOp {
		t.Fatalf("cov002 op = %q, want %q", cov2Rec.Op, CoverageOp)
	}
	receipt2 := ExtractCoverageReceipt(cov2Rec, 0, false)
	if receipt2 == nil || receipt2.Summary.Sampled || receipt2.Summary.MeanDepth == nil || *receipt2.Summary.MeanDepth != 32.8 {
		t.Fatalf("cov002 unexpected coverage receipt: %+v", receipt2)
	}

	if byID["20260301-100002-sex001"].Op != DetectSexOp {
		t.Fatalf("sex001 op = %q, want %q", byID["20260301-100002-sex001"].Op, DetectSexOp)
	}
	vcfRec, err := ReadRecord(filepath.Join(jobsDir, "20260301-100003-vcf001.json"))
	if err != nil {
		t.Fatalf("ReadRecord vcf001: %v", err)
	}
	if vcfRec.Op != "inspect" {
		t.Fatalf("vcf001 op = %q, want inspect", vcfRec.Op)
	}
	if vcfRec.Params["input"] != vcfPath {
		t.Fatalf("vcf001 expected params.input=%q, got %#v", vcfPath, vcfRec.Params["input"])
	}
	if _, hasOutdir := vcfRec.Params["outdir"]; hasOutdir {
		t.Fatalf("vcf001 expected params.outdir removed, got %#v", vcfRec.Params)
	}

	// 3. Second startup takes the Go fast-path without spawning Python at all!
	secondOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		RunPython: func(context.Context, []string) error {
			t.Fatal("expected Go fast-path to skip spawning Python when marker is current")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("second EnsureStartupMigration: %v", err)
	}
	if secondOut.RanPython || secondOut.Skipped != "marker_current" {
		t.Fatalf("expected marker_current fast-path, got %+v", secondOut)
	}
}

func TestEnsureStartupMigrationEmptyWorkspaceSkipsPython(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(ws, "config.toml"), []byte("# empty\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(context.Context, []string) error {
			t.Fatal("expected empty workspace to skip spawning Python")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration empty workspace: %v", err)
	}
	if out.RanPython || out.Skipped != "no_candidates" {
		t.Fatalf("expected no_candidates skip, got %+v", out)
	}
}

func TestEnsureStartupMigrationReadOnlyModeSkipsAndWritesNothing(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	jobFile := filepath.Join(jobsDir, "20260301-100000-cov001.json")
	writeJSONFixture(t, jobFile,
		legacyCoverageJobRecord("20260301-100000-cov001", "info/coverage-sample", "info coverage-sample", filepath.Join(ws, "a.bam"), 30.0, 99.0))

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ReadOnly:     true,
		RunPython: func(context.Context, []string) error {
			t.Fatal("read-only mode must not spawn Python")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration read-only: %v", err)
	}
	if out.RanPython || out.Skipped != "read_only" {
		t.Fatalf("expected read_only skip, got %+v", out)
	}
	raw, err := os.ReadFile(jobFile)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"info/coverage-sample"`) {
		t.Fatalf("read-only mode must not rewrite legacy job record: %s", string(raw))
	}
	if pathExists(filepath.Join(ws, "server", MigrationMarkerFilename)) {
		t.Fatal("read-only mode must not create command-migration.json")
	}
}

func TestEnsureStartupMigrationExplicitConfigIsolation(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	root := t.TempDir()
	dirA := filepath.Join(root, "out_a")
	dirB := filepath.Join(root, "out_b")
	jobsDir := filepath.Join(root, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	manifestA := filepath.Join(dirA, "a.manifest.json")
	manifestB := filepath.Join(dirB, "b.manifest.json")
	for _, p := range []string{manifestA, manifestB} {
		writeJSONFixture(t, p, map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   "info calculate-coverage",
			"status":    "ok",
			"exit_code": 0,
			"inputs":    []any{},
			"outputs":   []any{},
			"metrics":   map[string]any{},
			"warnings":  []any{},
			"resources": []any{},
		})
	}
	cfgPath := filepath.Join(root, "config.toml")
	cfgTOML := "output_directory = " + jsonString(dirA) + "\n"
	if err := os.WriteFile(cfgPath, []byte(cfgTOML), 0o600); err != nil {
		t.Fatal(err)
	}

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:    jobsDir,
		ConfigPath: cfgPath,
		Executable: pyExec,
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration with config: %v", err)
	}
	if !out.RanPython {
		t.Fatalf("expected Python migration to run for configured output_directory, got %+v", out)
	}
	rawA, _ := os.ReadFile(manifestA)
	rawB, _ := os.ReadFile(manifestB)
	if !strings.Contains(string(rawA), `"qc coverage"`) {
		t.Fatalf("expected configured dirA manifest to be migrated, got: %s", string(rawA))
	}
	if !strings.Contains(string(rawB), `"info calculate-coverage"`) {
		t.Fatalf("expected unconfigured dirB manifest to remain untouched, got: %s", string(rawB))
	}
}

func TestEnsureStartupMigrationReRunsOnOlderMarkerOrInProgress(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	stateDir := filepath.Join(ws, "server")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", "info/coverage-sample", "info coverage-sample", filepath.Join(ws, "a.bam"), 25.0, 98.0))

	resolvedJobs, _ := filepath.EvalSymlinks(jobsDir)
	resolvedWS, _ := filepath.EvalSymlinks(ws)
	markerPath := filepath.Join(stateDir, MigrationMarkerFilename)

	// 1. Older version (< ExpectedMigrationVersion) MUST re-run Python.
	writeJSONFixture(t, markerPath, map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion - 1,
		"migrated_roots": []string{resolvedJobs, resolvedWS},
		"missing_roots":  []string{},
	})
	var called int
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(_ context.Context, args []string) error {
			called++
			return nil
		},
	})
	if err != nil || !out.RanPython || called != 1 {
		t.Fatalf("expected older marker to trigger migration: out=%+v called=%d err=%v", out, called, err)
	}

	// 2. Current version + in-progress file MUST re-run Python for recovery.
	writeJSONFixture(t, markerPath, map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion,
		"migrated_roots": []string{resolvedJobs, resolvedWS},
		"missing_roots":  []string{},
	})
	writeJSONFixture(t, filepath.Join(stateDir, MigrationInProgressFilename), map[string]any{
		"schema": MigrationMarkerSchema,
		"roots":  []string{resolvedJobs},
	})
	out, err = EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(_ context.Context, args []string) error {
			called++
			return nil
		},
	})
	if err != nil || !out.RanPython || called != 2 {
		t.Fatalf("expected in-progress marker to trigger recovery: out=%+v called=%d err=%v", out, called, err)
	}
}

func TestEnsureStartupMigrationReadOnlyDirSkipsCleanly(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("chmod 0o500 read-only directory test is Unix-specific")
	}
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", "info/coverage-sample", "info coverage-sample", filepath.Join(ws, "a.bam"), 25.0, 98.0))
	if err := os.Chmod(jobsDir, 0o500); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = os.Chmod(jobsDir, 0o700) }()

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(context.Context, []string) error {
			t.Fatal("unwritable jobsDir must not spawn Python")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration unwritable dir: %v", err)
	}
	if out.RanPython || out.Skipped != "not_writable" {
		t.Fatalf("expected not_writable skip, got %+v", out)
	}
}

func TestEnsureStartupMigrationMissingPythonReturnsError(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", "info/coverage-sample", "info coverage-sample", filepath.Join(ws, "a.bam"), 25.0, 98.0))

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		Executable:   filepath.Join(ws, "nonexistent-python-binary"),
	})
	if err == nil || !out.RanPython {
		t.Fatalf("expected non-nil error with RanPython=true for missing python, got out=%+v err=%v", out, err)
	}
}

func jsonString(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}
