package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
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
		if cand == "python3" || cand == "python" {
			other := "python"
			if cand == "python" {
				other = "python3"
			}
			found, err := testruntime.Python(t, cand, other)
			if err != nil {
				continue
			}
			abs = found
		}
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
	if got := ResolveMigrationStateDir("/ws/server/jobs", "/ws", "/sup"); got != filepath.FromSlash("/ws") {
		t.Fatalf("expected /ws for canonical <state>/server/jobs, got %q", got)
	}
	if got := ResolveMigrationStateDir("/state/server/jobs", "", ""); got != filepath.FromSlash("/state") {
		t.Fatalf("expected /state for <state>/server/jobs, got %q", got)
	}
	if got := ResolveMigrationStateDir("/custom/state/jobs", "", ""); got != filepath.FromSlash("/custom/state") {
		t.Fatalf("expected /custom/state for non-server/jobs layout, got %q", got)
	}
	if got := ResolveMigrationStateDir("/custom/my-jobs", "/ws", ""); got != filepath.FromSlash("/custom") {
		t.Fatalf("expected /custom for custom jobs dir, got %q", got)
	}
	if got := ResolveMigrationStateDir("", "/ws", "/sup"); got != filepath.FromSlash("/ws") {
		t.Fatalf("expected /ws fallback when jobsDir empty, got %q", got)
	}
	if got := ResolveMigrationStateDir("", "", "/sup"); got != filepath.FromSlash("/sup") {
		t.Fatalf("expected /sup fallback when jobsDir and workspaceDir empty, got %q", got)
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
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), bamPath, 31.4, 99.1))
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100001-cov002.json"),
		legacyCoverageJobRecord("20260301-100001-cov002", legacyOp("info:calculate-coverage"), legacyCmd("info:calculate-coverage"), bamPath, 32.8, 99.4))
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100002-sex001.json"), map[string]any{
		"schema":  RecordSchema,
		"id":      "20260301-100002-sex001",
		"op":      legacyOp("sample:detect-sex"),
		"kind":    "job",
		"params":  map[string]any{"input": bamPath},
		"status":  "succeeded",
		"created": "2026-03-01T10:02:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   legacyCmd("sample:detect-sex"),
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
		"op":      legacyOp("vcf:info"),
		"kind":    "job",
		"params":  map[string]any{"vcf_input": vcfPath, "outdir": ws},
		"status":  "succeeded",
		"created": "2026-03-01T10:03:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   legacyCmd("vcf:info"),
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
	expectedStateDir := ws
	if out.StateDir != expectedStateDir {
		t.Fatalf("expected single authoritative state dir %q, got %q", expectedStateDir, out.StateDir)
	}
	markerPath := filepath.Join(expectedStateDir, MigrationMarkerFilename)
	if _, serr := os.Stat(markerPath); serr != nil {
		t.Fatalf("expected migration marker at %s: %v", markerPath, serr)
	}
	if pathExists(filepath.Join(ws, "server", MigrationMarkerFilename)) {
		t.Fatal("marker must live in <state>, not split under <state>/server")
	}

	// 2. jobs.NewManager immediately sees migrated qc/coverage, library/facts/detect-sex, and inspect records!
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir:    jobsDir,
		ConfigPath: cfgPath,
		Allowed:    []string{ws},
	}))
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
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 30.0, 99.0))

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
	if !strings.Contains(string(raw), "\""+legacyOp("info:coverage-sample")+"\"") {
		t.Fatalf("read-only mode must not rewrite legacy job record: %s", string(raw))
	}
	if pathExists(filepath.Join(ws, MigrationMarkerFilename)) ||
		pathExists(filepath.Join(ws, "server", MigrationMarkerFilename)) {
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
			"command":   legacyCmd("info:calculate-coverage"),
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
	if !strings.Contains(string(rawB), "\""+legacyCmd("info:calculate-coverage")+"\"") {
		t.Fatalf("expected unconfigured dirB manifest to remain untouched, got: %s", string(rawB))
	}
}

func TestEnsureStartupMigrationRefusesNewerData(t *testing.T) {
	marker := func(version int, padding int) []byte {
		return fmt.Appendf(nil, `{"schema":%q,"version":%d,"pad":%q}`,
			MigrationMarkerSchema, version, strings.Repeat("x", padding))
	}
	for _, tc := range []struct {
		name    string
		content []byte
		want    error
	}{
		{"newer", marker(ExpectedMigrationVersion+1, 0), ErrNewerData},
		{"newer, over 10 MiB", marker(ExpectedMigrationVersion+1, 10<<20), ErrNewerData},
		{"over the read limit", marker(ExpectedMigrationVersion, maxMigrationMarkerBytes), ErrUnreadableMarker},
		{"empty", nil, ErrUnreadableMarker},
		{"truncated", marker(ExpectedMigrationVersion, 0)[:20], ErrUnreadableMarker},
		{"no version", []byte(`{"schema":"` + MigrationMarkerSchema + `"}`), ErrUnreadableMarker},
		{"other schema", []byte(`{"schema":"x","version":1}`), ErrUnreadableMarker},
		{"current", marker(ExpectedMigrationVersion, 0), nil},
	} {
		for _, name := range []string{MigrationMarkerFilename, MigrationInProgressFilename} {
			t.Run(tc.name+"/"+name, func(t *testing.T) {
				ws := t.TempDir()
				jobsDir := filepath.Join(ws, "server", "jobs")
				if err := os.MkdirAll(jobsDir, 0o700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(ws, name), tc.content, 0o600); err != nil {
					t.Fatal(err)
				}
				if err := RefuseNewerData(context.Background(), "", ws); !errors.Is(err, tc.want) {
					t.Fatalf("RefuseNewerData = %v, want %v", err, tc.want)
				}
				if tc.want == nil {
					return
				}
				_, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
					JobsDir: jobsDir,
					RunPython: func(context.Context, []string) error {
						t.Error("migration ran")
						return nil
					},
				})
				if !errors.Is(err, tc.want) {
					t.Fatalf("EnsureStartupMigration = %v, want %v", err, tc.want)
				}
			})
		}
	}
	t.Run("a folder in its place", func(t *testing.T) {
		ws := t.TempDir()
		if err := os.Mkdir(filepath.Join(ws, MigrationMarkerFilename), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := RefuseNewerData(context.Background(), ws); !errors.Is(err, ErrUnreadableMarker) {
			t.Fatalf("RefuseNewerData = %v", err)
		}
	})
	t.Run("no marker", func(t *testing.T) {
		if err := RefuseNewerData(context.Background(), t.TempDir()); err != nil {
			t.Fatal(err)
		}
	})
}

func TestEnsureStartupMigrationReRunsOnOlderMarkerOrInProgress(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	stateDir := ws
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))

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
		"schema":  MigrationMarkerSchema,
		"version": ExpectedMigrationVersion,
		"roots":   []string{resolvedJobs},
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
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))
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
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))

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

func TestEnsureStartupMigrationSingleAuthoritativeStateDirNoServerSplit(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))

	resolvedJobs, _ := filepath.EvalSymlinks(jobsDir)
	resolvedWS, _ := filepath.EvalSymlinks(ws)

	// A stale/orphan marker placed under <state>/server/ MUST NOT satisfy the
	// authoritative <state>/command-migration.json fast-path.
	writeJSONFixture(t, filepath.Join(ws, "server", MigrationMarkerFilename), map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion,
		"migrated_roots": []string{resolvedJobs, resolvedWS},
		"missing_roots":  []string{},
	})

	var capturedArgs []string
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(_ context.Context, args []string) error {
			capturedArgs = append([]string{}, args...)
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration: %v", err)
	}
	if !out.RanPython {
		t.Fatalf("expected Python to run when <state>/command-migration.json is missing, got %+v", out)
	}
	if out.StateDir != ws {
		t.Fatalf("expected StateDir=%q, got %q", ws, out.StateDir)
	}
	foundStateArg := ""
	for i := 0; i+1 < len(capturedArgs); i++ {
		if capturedArgs[i] == "--state-dir" {
			foundStateArg = capturedArgs[i+1]
			break
		}
	}
	if foundStateArg != ws {
		t.Fatalf("expected --state-dir %q, got %q (args=%v)", ws, foundStateArg, capturedArgs)
	}
}

func TestEnsureStartupMigrationDefaultTimeoutAndLockTimeoutFlag(t *testing.T) {
	if DefaultMigrationTimeout != 8*time.Second {
		t.Fatalf("DefaultMigrationTimeout = %v, want 8s (inside Tauri 15s deadline)", DefaultMigrationTimeout)
	}
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))

	var capturedArgs []string
	var deadlineRemaining time.Duration
	_, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(ctx context.Context, args []string) error {
			capturedArgs = append([]string{}, args...)
			dl, ok := ctx.Deadline()
			if !ok {
				t.Fatal("expected bounded context deadline")
			}
			deadlineRemaining = time.Until(dl)
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration: %v", err)
	}
	if deadlineRemaining <= 0 || deadlineRemaining > DefaultMigrationTimeout+time.Second {
		t.Fatalf("unexpected deadline remaining: %v", deadlineRemaining)
	}
	lockTimeoutArg := ""
	for i := 0; i+1 < len(capturedArgs); i++ {
		if capturedArgs[i] == "--lock-timeout" {
			lockTimeoutArg = capturedArgs[i+1]
			break
		}
	}
	if lockTimeoutArg == "" {
		t.Fatalf("expected --lock-timeout flag in args: %v", capturedArgs)
	}
	parsed, err := strconv.ParseFloat(lockTimeoutArg, 64)
	if err != nil || parsed <= 0 || parsed >= DefaultMigrationTimeout.Seconds() {
		t.Fatalf("expected 0 < --lock-timeout < %v, got %q (err=%v)", DefaultMigrationTimeout.Seconds(), lockTimeoutArg, err)
	}
}

func TestEnsureStartupMigrationCancelReapsProcessGroup(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	pidFile := filepath.Join(ws, "pids.txt")
	// Spawn a python process that spawns a grandchild sleeping 30s and records both PIDs.
	helperScript := filepath.Join(ws, "sleeper.py")
	scriptBody := `import os, subprocess, sys, time
pid_file = sys.argv[1]
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
with open(pid_file, "w", encoding="utf-8") as fh:
    fh.write(f"{os.getpid()}\n{child.pid}\n")
    fh.flush()
time.sleep(30)
`
	if err := os.WriteFile(helperScript, []byte(scriptBody), 0o600); err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	doneCh := make(chan error, 1)
	go func() {
		_, err := runCommandMigrationPython(ctx, StartupMigrationOptions{
			Executable: pyExec,
		}, []string{helperScript, pidFile})
		doneCh <- err
	}()

	var pids []int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		raw, err := os.ReadFile(pidFile)
		if err == nil {
			lines := strings.Fields(string(raw))
			if len(lines) == 2 {
				p1, e1 := strconv.Atoi(lines[0])
				p2, e2 := strconv.Atoi(lines[1])
				if e1 == nil && e2 == nil {
					pids = []int{p1, p2}
					break
				}
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	if len(pids) != 2 {
		cancel()
		t.Fatal("timed out waiting for helper script to record parent and grandchild PIDs")
	}

	cancelStart := time.Now()
	cancel()

	select {
	case err := <-doneCh:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("expected context.Canceled, got %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("runCommandMigrationPython did not return promptly after cancellation")
	}
	if elapsed := time.Since(cancelStart); elapsed > 4*time.Second {
		t.Fatalf("cancellation teardown took too long: %v", elapsed)
	}

	// Verify both parent and grandchild were terminated on all platforms (including Windows).
	checkDeadline := time.Now().Add(3 * time.Second)
	for _, pid := range pids {
		dead := false
		for time.Now().Before(checkDeadline) {
			if runner.ProbeDirectChildLiveness(pid) == runner.ChildLivenessExited {
				dead = true
				break
			}
			time.Sleep(20 * time.Millisecond)
		}
		if !dead {
			t.Fatalf("expected PID %d to be dead after cancellation (liveness=%v)", pid, runner.ProbeDirectChildLiveness(pid))
		}
	}
}

func TestEnsureStartupMigrationDrainsLargeOutputAndSurfacesStderrWarnings(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	// Emit >256 KiB to BOTH stdout and stderr (far exceeding typical 64 KiB OS pipe buffers)
	// and exit 0 so any un-drained pipe would deadlock.
	noisyScript := filepath.Join(ws, "noisy.py")
	scriptBody := `import sys
sys.stderr.write("WARNING: migration skipped locked root\n")
sys.stdout.write("O" * (256 * 1024))
sys.stdout.flush()
sys.stderr.write("E" * (256 * 1024))
sys.stderr.flush()
`
	if err := os.WriteFile(noisyScript, []byte(scriptBody), 0o600); err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	stderrText, err := runCommandMigrationPython(ctx, StartupMigrationOptions{
		Executable: pyExec,
	}, []string{noisyScript})
	if err != nil {
		t.Fatalf("expected noisy exit-0 subprocess to succeed without pipe deadlock, got %v", err)
	}
	if !strings.HasPrefix(stderrText, "WARNING: migration skipped locked root") {
		t.Fatalf("expected stderr warning prefix preserved, got %q", stderrText[:min(len(stderrText), 80)])
	}
	if len(stderrText) > maxMigrationOutputBytes {
		t.Fatalf("expected retained stderr <= %d bytes, got %d", maxMigrationOutputBytes, len(stderrText))
	}

	// Also test real Python lock-busy skip warning surfaced via StartupMigrationOutcome.Stderr on exit 0.
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))
	ownerLock, err := acquireOwnerLock(jobsDir)
	if err != nil {
		t.Fatalf("acquireOwnerLock: %v", err)
	}
	defer ownerLock.Release()

	cfgPath := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("# locked test\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration under owner.guard lock: %v", err)
	}
	if !out.RanPython {
		t.Fatalf("expected Python to run, got %+v", out)
	}
	if out.Stderr == "" || !strings.Contains(out.Stderr, "skipped") {
		t.Fatalf("expected lock-busy warning surfaced in outcome.Stderr even on exit 0, got %q", out.Stderr)
	}
}

func TestReadMigrationConfigAliasesAndExclusions(t *testing.T) {
	dir := t.TempDir()
	outAlias := filepath.Join(dir, "out_alias")
	genomesAlias := filepath.Join(dir, "genomes_alias")
	refAlias := filepath.Join(dir, "ref_alias")
	refGenome := filepath.Join(dir, "ref_genome")
	tmpDir := filepath.Join(dir, "tmp_dir")
	allowedDir := filepath.Join(dir, "allowed_dir")

	cfg1 := filepath.Join(dir, "aliases.toml")
	toml1 := strings.Join([]string{
		"outdir = " + jsonString(outAlias),
		"genomes = " + jsonString(genomesAlias),
		"reflib = " + jsonString(refAlias),
		"reference_genome_library = " + jsonString(refGenome),
		"temp_directory = " + jsonString(tmpDir),
		"server_allowed_paths = [" + jsonString(allowedDir) + "]",
	}, "\n") + "\n"
	if err := os.WriteFile(cfg1, []byte(toml1), 0o600); err != nil {
		t.Fatal(err)
	}
	roots, excludes, usable, err := readMigrationConfig(context.Background(), cfg1)
	if err != nil {
		t.Fatalf("readMigrationConfig(cfg1): %v", err)
	}
	if !usable {
		t.Fatalf("expected regular cfg1 to be usable")
	}
	wantRoots := map[string]bool{outAlias: true, genomesAlias: true, allowedDir: true}
	for _, r := range roots {
		delete(wantRoots, r)
	}
	if len(wantRoots) != 0 {
		t.Fatalf("missing alias roots %v (got roots=%v)", wantRoots, roots)
	}
	wantExcludes := map[string]bool{refAlias: true, refGenome: true, tmpDir: true}
	for _, e := range excludes {
		delete(wantExcludes, e)
	}
	if len(wantExcludes) != 0 {
		t.Fatalf("missing excluded dirs %v (got excludes=%v)", wantExcludes, excludes)
	}

	// Canonical keys must win over aliases (matching Python config.py precedence).
	canonicalOut := filepath.Join(dir, "canonical_out")
	canonicalLib := filepath.Join(dir, "canonical_lib")
	cfg2 := filepath.Join(dir, "precedence.toml")
	toml2 := strings.Join([]string{
		"output_directory = " + jsonString(canonicalOut),
		"outdir = " + jsonString(outAlias),
		"mygenomes_library = " + jsonString(canonicalLib),
		"dataset_library = " + jsonString(genomesAlias),
	}, "\n") + "\n"
	if err := os.WriteFile(cfg2, []byte(toml2), 0o600); err != nil {
		t.Fatal(err)
	}
	roots2, _, usable2, err := readMigrationConfig(context.Background(), cfg2)
	if err != nil {
		t.Fatalf("readMigrationConfig(cfg2): %v", err)
	}
	if !usable2 {
		t.Fatalf("expected regular cfg2 to be usable")
	}
	for _, r := range roots2 {
		if r == outAlias || r == genomesAlias {
			t.Fatalf("expected canonical keys to override aliases, got %v", roots2)
		}
	}
}

func TestEnsureStartupMigrationExcludesReflibAndTempDirForFastPathParity(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	outAliasDir := filepath.Join(ws, "out_via_alias")
	genomesAliasDir := filepath.Join(ws, "genomes_via_alias")
	refLibDir := filepath.Join(ws, "references")
	tempDir := filepath.Join(ws, "tmp")

	outManifest := filepath.Join(outAliasDir, "out.manifest.json")
	genomesManifest := filepath.Join(genomesAliasDir, "g.manifest.json")
	refManifest := filepath.Join(refLibDir, "ref.manifest.json")
	tmpManifest := filepath.Join(tempDir, "tmp.manifest.json")
	for _, p := range []string{outManifest, genomesManifest, refManifest, tmpManifest} {
		writeJSONFixture(t, p, map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   legacyCmd("info:calculate-coverage"),
			"status":    "ok",
			"exit_code": 0,
			"inputs":    []any{},
			"outputs":   []any{},
			"metrics":   map[string]any{},
			"warnings":  []any{},
			"resources": []any{},
		})
	}

	cfgPath := filepath.Join(ws, "config.toml")
	cfgTOML := strings.Join([]string{
		"outdir = " + jsonString(outAliasDir),
		"genomes = " + jsonString(genomesAliasDir),
		"reference_library = " + jsonString(refLibDir),
		"temp_directory = " + jsonString(tempDir),
	}, "\n") + "\n"
	if err := os.WriteFile(cfgPath, []byte(cfgTOML), 0o600); err != nil {
		t.Fatal(err)
	}

	// Even if a caller passes reference_library or temp_directory inside ExtraRoots,
	// Go filters them out so Go and Python target sets match 1:1.
	first, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		ExtraRoots:   []string{refLibDir, tempDir},
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("first EnsureStartupMigration: %v", err)
	}
	if !first.RanPython {
		t.Fatalf("expected Python to run on first startup, got %+v", first)
	}

	rawOut, _ := os.ReadFile(outManifest)
	rawGenomes, _ := os.ReadFile(genomesManifest)
	rawRef, _ := os.ReadFile(refManifest)
	rawTmp, _ := os.ReadFile(tmpManifest)
	if !strings.Contains(string(rawOut), `"qc coverage"`) {
		t.Fatalf("expected outdir alias manifest migrated, got: %s", string(rawOut))
	}
	if !strings.Contains(string(rawGenomes), `"qc coverage"`) {
		t.Fatalf("expected genomes alias manifest migrated, got: %s", string(rawGenomes))
	}
	if !strings.Contains(string(rawRef), "\""+legacyCmd("info:calculate-coverage")+"\"") {
		t.Fatalf("reference_library must remain excluded, got: %s", string(rawRef))
	}
	if !strings.Contains(string(rawTmp), "\""+legacyCmd("info:calculate-coverage")+"\"") {
		t.Fatalf("temp_directory must remain excluded, got: %s", string(rawTmp))
	}

	// Second startup MUST hit marker_current without spawning Python!
	second, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		ExtraRoots:   []string{refLibDir, tempDir},
		RunPython: func(context.Context, []string) error {
			t.Fatal("expected marker_current fast-path when reference_library and temp_directory are populated")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("second EnsureStartupMigration: %v", err)
	}
	if second.RanPython || second.Skipped != "marker_current" {
		t.Fatalf("expected marker_current on second startup, got %+v", second)
	}
}

func TestEnsureStartupMigrationDetectsNestedJobsAndStateManifests(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	// 1. Nested jobs/run/result.json inside jobsDir must NOT be skipped as no_candidates.
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	nestedResult := filepath.Join(jobsDir, "run", "result.json")
	writeJSONFixture(t, nestedResult, map[string]any{
		"schema":    "wgsextract.result/1",
		"command":   legacyCmd("info:calculate-coverage"),
		"status":    "ok",
		"exit_code": 0,
		"inputs":    []any{},
		"outputs":   []any{},
		"metrics":   map[string]any{},
		"warnings":  []any{},
		"resources": []any{},
	})
	cfgPath := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("# nested test\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	first, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("first EnsureStartupMigration nested jobs: %v", err)
	}
	if !first.RanPython {
		t.Fatalf("expected nested jobs/run/result.json to trigger Python migration, got %+v", first)
	}
	rawNested, _ := os.ReadFile(nestedResult)
	if !strings.Contains(string(rawNested), `"qc coverage"`) {
		t.Fatalf("expected nested jobs/run/result.json to be migrated, got: %s", string(rawNested))
	}

	// 2. Newly appearing <stateDir>/last-run.json must invalidate the existing marker.
	lastRunPath := filepath.Join(ws, "last-run.json")
	writeJSONFixture(t, lastRunPath, map[string]any{
		"schema": "wgsextract.last-run/1",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   legacyCmd("info:calculate-coverage"),
			"status":    "ok",
			"exit_code": 0,
			"inputs":    []any{},
			"outputs":   []any{},
			"metrics":   map[string]any{},
			"warnings":  []any{},
			"resources": []any{},
		},
	})
	second, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("second EnsureStartupMigration after last-run.json appeared: %v", err)
	}
	if !second.RanPython {
		t.Fatalf("expected newly appearing last-run.json to trigger migration, got %+v", second)
	}
	rawLastRun, _ := os.ReadFile(lastRunPath)
	if !strings.Contains(string(rawLastRun), `"qc coverage"`) {
		t.Fatalf("expected last-run.json to be migrated, got: %s", string(rawLastRun))
	}

	// 3. Subsequent startup hits marker_current because last-run.json is now recorded.
	third, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   cfgPath,
		RunPython: func(context.Context, []string) error {
			t.Fatal("expected marker_current once last-run.json is recorded")
			return nil
		},
	})
	if err != nil || third.RanPython || third.Skipped != "marker_current" {
		t.Fatalf("expected marker_current after last-run.json migrated, got out=%+v err=%v", third, err)
	}
}

func TestMigrationPathComparisonIsCaseSensitive(t *testing.T) {
	pUpper := filepath.Join(string(filepath.Separator), "Data", "Out")
	pLower := filepath.Join(string(filepath.Separator), "Data", "out")

	if normMigrationPathKey(pUpper) == normMigrationPathKey(pLower) {
		t.Fatalf("normMigrationPathKey must preserve case conservatively: %q == %q", pUpper, pLower)
	}
	deduped := dedupePaths([]string{pUpper, pLower})
	if len(deduped) != 2 {
		t.Fatalf("dedupePaths must not fold differing case spellings: got %v", deduped)
	}

	// Marker recording differing-case spelling MUST NOT falsely cover a root on fast-path.
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	outDir := filepath.Join(root, "Out")
	if err := os.MkdirAll(outDir, 0o700); err != nil {
		t.Fatal(err)
	}
	resolvedOut, err := filepath.EvalSymlinks(outDir)
	if err != nil {
		t.Fatal(err)
	}
	wrongCase := filepath.Join(filepath.Dir(resolvedOut), "out")
	markerPath := filepath.Join(root, MigrationMarkerFilename)
	writeJSONFixture(t, markerPath, map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion,
		"migrated_roots": []string{wrongCase},
		"missing_roots":  []string{},
	})
	if ok, err := isMigrationMarkerCurrent(context.Background(), markerPath, []string{outDir}); err != nil || ok {
		t.Fatalf("differing-case marker entry %q must not falsely cover %q (ok=%v err=%v)", wrongCase, outDir, ok, err)
	}

	// Exact matching spelling hits the fast-path.
	writeJSONFixture(t, markerPath, map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion,
		"migrated_roots": []string{resolvedOut},
		"missing_roots":  []string{},
	})
	if ok, err := isMigrationMarkerCurrent(context.Background(), markerPath, []string{outDir}); err != nil || !ok {
		t.Fatalf("exact-case marker entry %q should cover %q (ok=%v err=%v)", resolvedOut, outDir, ok, err)
	}
}

func TestMigrationExclusionComparisonIsCaseSensitive(t *testing.T) {
	refUpper := filepath.Join(string(filepath.Separator), "data", "Ref")
	refLower := filepath.Join(string(filepath.Separator), "data", "ref")
	refUpperSub := filepath.Join(refUpper, "sub", "a.json")
	refLowerSub := filepath.Join(refLower, "sub", "a.json")
	refSibling := filepath.Join(string(filepath.Separator), "data", "Ref2", "a.json")

	if !isSubpathOrEqual(refUpper, refUpper) {
		t.Fatalf("expected %q to match itself", refUpper)
	}
	if !isSubpathOrEqual(refUpper, refUpperSub) {
		t.Fatalf("expected %q to contain %q", refUpper, refUpperSub)
	}
	if isSubpathOrEqual(refUpper, refLower) {
		t.Fatalf("case-distinct sibling %q must NOT match %q", refLower, refUpper)
	}
	if isSubpathOrEqual(refUpper, refLowerSub) {
		t.Fatalf("descendant of case-distinct sibling %q must NOT match %q", refLowerSub, refUpper)
	}
	if isSubpathOrEqual(refUpper, refSibling) {
		t.Fatalf("prefix-similar sibling %q must NOT match %q", refSibling, refUpper)
	}

	// Real filesystem check on case-sensitive volumes.
	root := t.TempDir()
	upperDir := filepath.Join(root, "Ref")
	lowerDir := filepath.Join(root, "ref")
	if err := os.MkdirAll(upperDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(lowerDir, 0o700); err != nil {
		t.Fatal(err)
	}
	uInfo, err1 := os.Stat(upperDir)
	lInfo, err2 := os.Stat(lowerDir)
	if err1 == nil && err2 == nil && !os.SameFile(uInfo, lInfo) {
		excluded, err := resolveExcludedPaths(context.Background(), []string{upperDir})
		if err != nil {
			t.Fatalf("resolveExcludedPaths: %v", err)
		}
		if !isPathExcluded(upperDir, excluded) {
			t.Fatalf("expected %q to be excluded", upperDir)
		}
		if isPathExcluded(lowerDir, excluded) {
			t.Fatalf("excluding %q must NOT suppress sibling %q", upperDir, lowerDir)
		}
	}
}

func TestEnsureStartupMigrationContextCancellationInterruptsDiscovery(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	writeJSONFixture(t, filepath.Join(jobsDir, "20260301-100000-cov001.json"),
		legacyCoverageJobRecord("20260301-100000-cov001", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "a.bam"), 25.0, 98.0))

	// 1. Pre-cancelled context aborts EnsureStartupMigration immediately without spawning Python.
	cancelledCtx, cancel := context.WithCancel(context.Background())
	cancel()
	out, err := EnsureStartupMigration(cancelledCtx, StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(context.Context, []string) error {
			t.Fatal("cancelled context must not invoke Python")
			return nil
		},
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got out=%+v err=%v", out, err)
	}
	if out.RanPython {
		t.Fatalf("expected RanPython=false on pre-cancelled context, got %+v", out)
	}

	// 2. Expired deadline aborts EnsureStartupMigration immediately with DeadlineExceeded.
	expiredCtx, expCancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer expCancel()
	out, err = EnsureStartupMigration(expiredCtx, StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		RunPython: func(context.Context, []string) error {
			t.Fatal("expired deadline must not invoke Python")
			return nil
		},
	})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("expected context.DeadlineExceeded, got out=%+v err=%v", out, err)
	}

	// 3. Candidate enumeration helpers abort immediately on cancelled context even when files exist.
	found, err := dirHasMigratableCandidates(cancelledCtx, jobsDir)
	if !errors.Is(err, context.Canceled) || found {
		t.Fatalf("dirHasMigratableCandidates: expected (false, context.Canceled), got (%v, %v)", found, err)
	}
	found, err = rootHasMigratableCandidates(cancelledCtx, ws, jobsDir, ws, nil)
	if !errors.Is(err, context.Canceled) || found {
		t.Fatalf("rootHasMigratableCandidates: expected (false, context.Canceled), got (%v, %v)", found, err)
	}

	// 4. Mid-discovery timeout during directory walk: runCtx is live at entry,
	// then expires while iterating directory entries; EnsureStartupMigration must
	// return DeadlineExceeded promptly without spawning Python.
	t.Run("timeout_during_directory_walk", func(t *testing.T) {
		walkWS := t.TempDir()
		walkJobs := filepath.Join(walkWS, "server", "jobs")
		if err := os.MkdirAll(walkJobs, 0o700); err != nil {
			t.Fatal(err)
		}
		// Populate non-candidate files so the walk iterates across entries instead of matching immediately.
		for i := 0; i < 40; i++ {
			p := filepath.Join(walkJobs, "note-"+strconv.Itoa(i)+".txt")
			if err := os.WriteFile(p, []byte("noop\n"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		origHook := migrationAfterDirEntry
		visited := 0
		migrationAfterDirEntry = func(ctx context.Context, _ string) {
			visited++
			select {
			case <-time.After(25 * time.Millisecond):
			case <-ctx.Done():
			}
		}
		t.Cleanup(func() { migrationAfterDirEntry = origHook })

		start := time.Now()
		out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
			JobsDir:      walkJobs,
			WorkspaceDir: walkWS,
			Timeout:      75 * time.Millisecond,
			RunPython: func(context.Context, []string) error {
				t.Fatal("timed-out discovery must not invoke Python")
				return nil
			},
		})
		elapsed := time.Since(start)
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected context.DeadlineExceeded during walk, got out=%+v err=%v", out, err)
		}
		if out.RanPython {
			t.Fatalf("expected RanPython=false on mid-discovery timeout, got %+v", out)
		}
		if visited == 0 || visited >= 40 {
			t.Fatalf("expected walk to enter discovery and abort mid-way, visited=%d/40", visited)
		}
		if elapsed > 1*time.Second {
			t.Fatalf("mid-discovery walk timeout took too long: %v", elapsed)
		}
	})

	// 5. Mid-discovery timeout during a stalled config read: EnsureStartupMigration
	// must abort on runCtx deadline instead of blocking indefinitely.
	t.Run("timeout_during_blocking_config_read", func(t *testing.T) {
		cfgWS := t.TempDir()
		cfgJobs := filepath.Join(cfgWS, "server", "jobs")
		if err := os.MkdirAll(cfgJobs, 0o700); err != nil {
			t.Fatal(err)
		}
		cfgPath := filepath.Join(cfgWS, "config.toml")
		if err := os.WriteFile(cfgPath, []byte("# stalled config\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		release := make(chan struct{})
		entered := make(chan struct{}, 1)
		origRead := migrationReadRegularFile
		migrationReadRegularFile = func(path string, allowSymlink bool, maxBytes int64) ([]byte, error) {
			if path == cfgPath {
				select {
				case entered <- struct{}{}:
				default:
				}
				<-release
			}
			return origRead(path, allowSymlink, maxBytes)
		}
		t.Cleanup(func() {
			close(release)
			migrationReadRegularFile = origRead
		})

		start := time.Now()
		out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
			JobsDir:      cfgJobs,
			WorkspaceDir: cfgWS,
			ConfigPath:   cfgPath,
			Timeout:      75 * time.Millisecond,
			RunPython: func(context.Context, []string) error {
				t.Fatal("timed-out config read must not invoke Python")
				return nil
			},
		})
		elapsed := time.Since(start)
		select {
		case <-entered:
		default:
			t.Fatal("expected config read hook to be entered during discovery")
		}
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected context.DeadlineExceeded during config read, got out=%+v err=%v", out, err)
		}
		if out.RanPython {
			t.Fatalf("expected RanPython=false on config read timeout, got %+v", out)
		}
		if elapsed > 1*time.Second {
			t.Fatalf("stalled config read timeout took too long: %v", elapsed)
		}
	})
}

func TestEnsureStartupMigrationKillsGrandchildHoldingStderrOnCancelAndGrace(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	// Helper spawns a grandchild holding stderr open for 30s, writes grandchild PID,
	// and exits 0 immediately so waitCh resolves while stderr pipe stays open.
	writeHelper := func(dir string) string {
		script := filepath.Join(dir, "orphan_stderr.py")
		body := `import subprocess, sys
pid_file = sys.argv[1]
child = subprocess.Popen(
    [sys.executable, "-c", "import sys, time; sys.stderr.write('grandchild alive\\n'); sys.stderr.flush(); time.sleep(30)"],
    stderr=sys.stderr,
    stdout=sys.stdout,
)
with open(pid_file, "w", encoding="utf-8") as fh:
    fh.write(f"{child.pid}\n")
    fh.flush()
`
		if err := os.WriteFile(script, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		return script
	}

	waitForPID := func(pidFile string) int {
		deadline := time.Now().Add(5 * time.Second)
		for time.Now().Before(deadline) {
			if raw, err := os.ReadFile(pidFile); err == nil {
				if pid, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && pid > 0 {
					return pid
				}
			}
			time.Sleep(15 * time.Millisecond)
		}
		t.Fatalf("timed out waiting for grandchild PID in %s", pidFile)
		return 0
	}

	assertPIDDead := func(pid int) {
		t.Helper()
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if runner.ProbeDirectChildLiveness(pid) == runner.ChildLivenessExited {
				return
			}
			time.Sleep(20 * time.Millisecond)
		}
		t.Fatalf("expected grandchild PID %d to be terminated (liveness=%v)", pid, runner.ProbeDirectChildLiveness(pid))
	}

	t.Run("cancel_during_drain", func(t *testing.T) {
		dir := t.TempDir()
		script := writeHelper(dir)
		pidFile := filepath.Join(dir, "grandchild.pid")

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()

		doneCh := make(chan error, 1)
		go func() {
			_, err := runCommandMigrationPython(ctx, StartupMigrationOptions{
				Executable: pyExec,
			}, []string{script, pidFile})
			doneCh <- err
		}()

		grandchildPID := waitForPID(pidFile)
		// Give parent a brief moment to exit so runCommandMigrationPython is in drainPipes.
		time.Sleep(100 * time.Millisecond)
		cancelStart := time.Now()
		cancel()

		select {
		case err := <-doneCh:
			if !errors.Is(err, context.Canceled) {
				t.Fatalf("expected context.Canceled, got %v", err)
			}
		case <-time.After(4 * time.Second):
			t.Fatal("runCommandMigrationPython did not abort drain promptly on ctx cancel")
		}
		if elapsed := time.Since(cancelStart); elapsed > 3*time.Second {
			t.Fatalf("cancel during drain took too long: %v", elapsed)
		}
		assertPIDDead(grandchildPID)
	})

	t.Run("grace_timeout_kills_grandchild", func(t *testing.T) {
		dir := t.TempDir()
		script := writeHelper(dir)
		pidFile := filepath.Join(dir, "grandchild.pid")

		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()

		start := time.Now()
		stderrText, err := runCommandMigrationPython(ctx, StartupMigrationOptions{
			Executable: pyExec,
		}, []string{script, pidFile})
		elapsed := time.Since(start)
		if err != nil {
			t.Fatalf("expected exit-0 parent with lingering grandchild to finish cleanly after grace teardown, got %v", err)
		}
		if elapsed > 6*time.Second {
			t.Fatalf("grace teardown took too long (%v); grandchild likely not killed", elapsed)
		}
		if !strings.Contains(stderrText, "grandchild alive") {
			t.Fatalf("expected captured stderr from grandchild, got %q", stderrText)
		}
		grandchildPID := waitForPID(pidFile)
		assertPIDDead(grandchildPID)
	})
}

func TestMigrationMarkerNotCurrentWhenPendingCohortRepairsExistForRoot(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	dirA := filepath.Join(root, "config_a")
	dirB := filepath.Join(root, "config_b")
	for _, d := range []string{dirA, dirB} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	resolvedA, err := filepath.EvalSymlinks(dirA)
	if err != nil {
		t.Fatal(err)
	}
	resolvedB, err := filepath.EvalSymlinks(dirB)
	if err != nil {
		t.Fatal(err)
	}

	markerPath := filepath.Join(root, MigrationMarkerFilename)
	writeJSONFixture(t, markerPath, map[string]any{
		"schema":         MigrationMarkerSchema,
		"version":        ExpectedMigrationVersion,
		"migrated_roots": []string{resolvedA, resolvedB},
		"missing_roots":  []string{},
		"pending_cohort_repairs": map[string]any{
			resolvedA: map[string]string{
				strings.Repeat("a", 64): strings.Repeat("b", 64),
			},
		},
	})

	// Root B has no pending cohort repair -> fast-path IS current for B!
	if ok, err := isMigrationMarkerCurrent(context.Background(), markerPath, []string{dirB}); err != nil || !ok {
		t.Fatalf("expected marker to remain current for root B without pending cohort repairs (ok=%v err=%v)", ok, err)
	}
	// Root A HAS a pending cohort repair -> fast-path MUST NOT skip A!
	if ok, err := isMigrationMarkerCurrent(context.Background(), markerPath, []string{dirA}); err != nil || ok {
		t.Fatalf("expected marker NOT to be current for root A while pending_cohort_repairs is non-empty (ok=%v err=%v)", ok, err)
	}
	if ok, err := isMigrationMarkerCurrent(context.Background(), markerPath, []string{dirA, dirB}); err != nil || ok {
		t.Fatalf("expected marker NOT to be current when any requested root has pending_cohort_repairs (ok=%v err=%v)", ok, err)
	}
}

func TestExtractMigrationPathsFromDocAndExcludeDirs(t *testing.T) {
	roots, excludes := ExtractMigrationPathsFromDoc(map[string]any{
		"dataset_library":          "/ext/mygenomes",
		"outdir":                   "/ext/out",
		"server_allowed_paths":     []string{"/ext/allowed1", "/ext/allowed2"},
		"reflib":                   "/ws/refs",
		"reference_genome_library": "/ws/refgenomes",
		"temp_directory":           "/ws/tmp",
	})
	wantRoots := []string{"/ext/mygenomes", "/ext/out", "/ext/allowed1", "/ext/allowed2"}
	if len(roots) != len(wantRoots) {
		t.Fatalf("roots = %v, want %v", roots, wantRoots)
	}
	for i := range wantRoots {
		if roots[i] != wantRoots[i] {
			t.Fatalf("roots[%d] = %q, want %q", i, roots[i], wantRoots[i])
		}
	}
	wantExcludes := []string{"/ws/refs", "/ws/refgenomes", "/ws/tmp"}
	if len(excludes) != len(wantExcludes) {
		t.Fatalf("excludes = %v, want %v", excludes, wantExcludes)
	}
	for i := range wantExcludes {
		if excludes[i] != wantExcludes[i] {
			t.Fatalf("excludes[%d] = %q, want %q", i, excludes[i], wantExcludes[i])
		}
	}

	pyExec := findRepoPythonForMigrationTest(t)

	root := t.TempDir()
	ws := filepath.Join(root, "ws")
	jobsDir := filepath.Join(ws, "server", "jobs")
	wsRefs := filepath.Join(ws, "refs")
	wsTmp := filepath.Join(ws, "tmp")
	wsData := filepath.Join(ws, "data")
	extMG := filepath.Join(root, "ext_mygenomes")
	extOut := filepath.Join(root, "ext_out")
	for _, d := range []string{jobsDir, wsRefs, wsTmp, wsData, extMG, extOut} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}

	legacyManifest := map[string]any{
		"schema":     "wgsextract.result/1",
		"command":    legacyCmd("info:calculate-coverage"),
		"status":     "ok",
		"exit_code":  0,
		"inputs":     []any{},
		"outputs":    []any{},
		"metrics":    map[string]any{},
		"warnings":   []any{},
		"resources":  []any{},
		"provenance": map[string]any{"version": "0.15.0"},
	}
	refFile := filepath.Join(wsRefs, "ref.manifest.json")
	tmpFile := filepath.Join(wsTmp, "tmp.manifest.json")
	wsFile := filepath.Join(wsData, "ws.manifest.json")
	mgFile := filepath.Join(extMG, "mg.manifest.json")
	outFile := filepath.Join(extOut, "out.manifest.json")
	for _, p := range []string{refFile, tmpFile, wsFile, mgFile, outFile} {
		writeJSONFixture(t, p, legacyManifest)
	}
	origRef, err := os.ReadFile(refFile)
	if err != nil {
		t.Fatal(err)
	}
	origTmp, err := os.ReadFile(tmpFile)
	if err != nil {
		t.Fatal(err)
	}

	opts := StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ExtraRoots:   []string{extMG, extOut},
		ExcludeDirs:  []string{wsRefs, wsTmp},
		Executable:   pyExec,
	}
	out1, err := EnsureStartupMigration(context.Background(), opts)
	if err != nil {
		t.Fatalf("EnsureStartupMigration failed: %v", err)
	}
	if !out1.RanPython {
		t.Fatalf("expected first startup migration to run Python, got %+v", out1)
	}

	// Excluded workspace subdirs MUST remain untouched.
	gotRef, _ := os.ReadFile(refFile)
	gotTmp, _ := os.ReadFile(tmpFile)
	if string(gotRef) != string(origRef) {
		t.Fatalf("excluded reference_library manifest was modified:\n%s", gotRef)
	}
	if string(gotTmp) != string(origTmp) {
		t.Fatalf("excluded temp_directory manifest was modified:\n%s", gotTmp)
	}

	// Workspace data + external ExtraRoots MUST be migrated.
	for _, p := range []string{wsFile, mgFile, outFile} {
		raw, rerr := os.ReadFile(p)
		if rerr != nil {
			t.Fatalf("read %s: %v", p, rerr)
		}
		var doc map[string]any
		if uerr := json.Unmarshal(raw, &doc); uerr != nil {
			t.Fatalf("unmarshal %s: %v", p, uerr)
		}
		if doc["command"] != "qc coverage" {
			t.Fatalf("%s command = %v, want 'qc coverage'", p, doc["command"])
		}
	}

	// Second startup hits the fast path.
	out2, err := EnsureStartupMigration(context.Background(), opts)
	if err != nil {
		t.Fatalf("second EnsureStartupMigration failed: %v", err)
	}
	if out2.RanPython || out2.Skipped != "marker_current" {
		t.Fatalf("expected marker_current fast path on second startup, got %+v", out2)
	}
}

func TestEnsureStartupMigrationNestedJobsDirUnderCanonicalJobsStore(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	canonicalJobs := filepath.Join(ws, "server", "jobs")
	nestedProfileJobs := filepath.Join(canonicalJobs, "profile-a")
	if err := os.MkdirAll(nestedProfileJobs, 0o700); err != nil {
		t.Fatal(err)
	}

	bamPath := filepath.Join(ws, "sample.bam")
	siblingJob := filepath.Join(canonicalJobs, "job-sibling.json")
	profileJob := filepath.Join(nestedProfileJobs, "job-profile-a.json")
	writeJSONFixture(t, siblingJob, legacyCoverageJobRecord(
		"job-sibling", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), bamPath, 30.0, 99.0,
	))
	writeJSONFixture(t, profileJob, legacyCoverageJobRecord(
		"job-profile-a", legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), bamPath, 30.0, 99.0,
	))
	origSibling, err := os.ReadFile(siblingJob)
	if err != nil {
		t.Fatal(err)
	}

	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      nestedProfileJobs,
		StateDir:     ws,
		WorkspaceDir: ws,
		Executable:   pyExec,
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration failed: %v", err)
	}
	if !out.RanPython {
		t.Fatalf("expected Python migration to run, got %+v", out)
	}

	gotProfileRaw, err := os.ReadFile(profileJob)
	if err != nil {
		t.Fatal(err)
	}
	var gotProfile map[string]any
	if err := json.Unmarshal(gotProfileRaw, &gotProfile); err != nil {
		t.Fatal(err)
	}
	if gotProfile["op"] != "qc/coverage" {
		t.Fatalf("nested profile-a job op = %v, want 'qc/coverage'", gotProfile["op"])
	}

	gotSibling, err := os.ReadFile(siblingJob)
	if err != nil {
		t.Fatal(err)
	}
	if string(gotSibling) != string(origSibling) {
		t.Fatalf("sibling job directly in <ws>/server/jobs was unexpectedly modified:\n%s", gotSibling)
	}
}

func legacyCmd(spec string) string { return strings.ReplaceAll(spec, ":", " ") }
func legacyOp(spec string) string  { return strings.ReplaceAll(spec, ":", "/") }

func TestMarkerReadDoesNotFollowAParentLinkSwappedIn(t *testing.T) {
	root := t.TempDir()
	parent, elsewhere := filepath.Join(root, "parent"), filepath.Join(root, "elsewhere")
	state := filepath.Join(parent, "state")
	for _, dir := range []string{state, filepath.Join(elsewhere, "state")} {
		writeJSONFixture(t, filepath.Join(dir, MigrationMarkerFilename), map[string]any{
			"schema": MigrationMarkerSchema, "version": ExpectedMigrationVersion,
		})
	}
	link := func(target, path string) error {
		if runtime.GOOS == "windows" {
			return exec.Command("cmd", "/c", "mklink", "/J", path, target).Run()
		}
		return os.Symlink(target, path)
	}

	// A folder reached through a link that was there all along still works.
	linked := filepath.Join(root, "linked")
	if err := link(parent, linked); err != nil {
		t.Skipf("cannot create links: %v", err)
	}
	if err := RefuseNewerData(context.Background(), filepath.Join(linked, "state")); err != nil {
		t.Fatalf("existing link: %v", err)
	}

	original := migrationCanonicalRoot
	t.Cleanup(func() { migrationCanonicalRoot = original })
	swapped := false
	migrationCanonicalRoot = func(dir string) (string, error) {
		resolved, err := original(dir)
		if !swapped {
			swapped = true
			if err := os.Rename(parent, parent+"-moved"); err != nil {
				t.Fatal(err)
			}
			if err := link(elsewhere, parent); err != nil {
				t.Fatal(err)
			}
		}
		return resolved, err
	}
	if raw, err := readMarkerSync(filepath.Join(state, MigrationMarkerFilename)); err == nil || isAbsent(err) {
		t.Fatalf("read through the swapped link: %q, %v", raw, err)
	}
}

func TestStartupMigrationScreensRawNetworkJobsDir(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix double-slash normalization")
	}
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{JobsDir: "/" + t.TempDir()})
	if err != nil || out.Skipped != "network_path" {
		t.Fatalf("raw network jobs root: %+v, %v", out, err)
	}
}

func TestStartupMigrationRecoveryWithoutCandidates(t *testing.T) {
	state := t.TempDir()
	writeJSONFixture(t, filepath.Join(state, MigrationInProgressFilename), map[string]any{"schema": MigrationMarkerSchema, "version": ExpectedMigrationVersion, "roots": []string{filepath.Join(state, "jobs")}})
	called := false
	out, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{JobsDir: filepath.Join(state, "jobs"), StateDir: state, RunPython: func(context.Context, []string) error { called = true; return nil }})
	if err != nil || !called {
		t.Fatalf("pending recovery skipped: %+v, %v", out, err)
	}
}

func TestMigrationSurfacesRealTreeTerminationTimeoutAfterLeaderSuccess(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Unix process-group fixture")
	}
	py, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Fatal(err)
	}
	script := `import subprocess,sys
child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(30)"],stdout=subprocess.PIPE)
child.stdout.readline()
print(child.pid,flush=True)
`
	proc, err := StartHardenedPython(context.Background(), PythonLaunchOptions{Executable: py, Args: []string{"-c", script}, CaptureStdout: true, CaptureStderr: true, TerminationTimeout: time.Nanosecond})
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = runner.TerminateProcessTree(ctx, proc.PID(), 0)
		_ = proc.Terminate()
		_ = proc.Wait()
	}()
	var child int
	if _, err := fmt.Fscanln(proc.Stdout(), &child); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for runner.ProbeDirectChildLiveness(proc.PID()) != runner.ChildLivenessExited {
		if time.Now().After(deadline) {
			t.Fatal("leader did not exit")
		}
		time.Sleep(time.Millisecond)
	}
	termErr := proc.Terminate()
	if termErr == nil {
		t.Fatal("fixture did not exhaust real tree-termination deadline")
	}
	waitErr := proc.Wait()
	if waitErr != nil {
		t.Fatalf("leader failed: %v", waitErr)
	}
	if err := migrationProcessError(context.Background(), waitErr, termErr, ""); err == nil {
		t.Fatal("successful leader hid failed descendant teardown")
	}
}
