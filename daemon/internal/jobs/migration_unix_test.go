//go:build !windows

package jobs

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestEnsureStartupMigrationRejectsFIFOConfigAndMarkerWithoutBlocking(t *testing.T) {
	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}

	// Create real FIFOs (named pipes with no writer, where os.ReadFile would block forever)
	// at BOTH config.toml and command-migration.json.
	fifoConfig := filepath.Join(ws, "config.toml")
	if err := syscall.Mkfifo(fifoConfig, 0o600); err != nil {
		t.Fatalf("mkfifo config.toml: %v", err)
	}
	fifoMarker := filepath.Join(ws, MigrationMarkerFilename)
	if err := syscall.Mkfifo(fifoMarker, 0o600); err != nil {
		t.Fatalf("mkfifo %s: %v", MigrationMarkerFilename, err)
	}

	// Also verify a symlink pointing to a FIFO is rejected by readMigrationConfig.
	fifoSymlink := filepath.Join(ws, "symlink-config.toml")
	if err := os.Symlink(fifoConfig, fifoSymlink); err != nil {
		t.Fatalf("symlink fifo config: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	start := time.Now()
	roots, excludes, usable, err := readMigrationConfig(ctx, fifoConfig)
	if err != nil || usable || len(roots) != 0 || len(excludes) != 0 {
		t.Fatalf("readMigrationConfig(fifo): got roots=%v excludes=%v usable=%v err=%v", roots, excludes, usable, err)
	}
	roots, excludes, usable, err = readMigrationConfig(ctx, fifoSymlink)
	if err != nil || usable || len(roots) != 0 || len(excludes) != 0 {
		t.Fatalf("readMigrationConfig(symlink->fifo): got roots=%v excludes=%v usable=%v err=%v", roots, excludes, usable, err)
	}
	ok, err := isMigrationMarkerCurrent(ctx, fifoMarker, []string{jobsDir})
	if err != nil || ok {
		t.Fatalf("isMigrationMarkerCurrent(fifo): expected (false, nil), got (%v, %v)", ok, err)
	}

	if err := RefuseNewerData(ctx, ws); !errors.Is(err, ErrUnreadableMarker) {
		t.Fatalf("RefuseNewerData(fifo) = %v, want ErrUnreadableMarker", err)
	}
	if err := os.Remove(fifoMarker); err != nil {
		t.Fatal(err)
	}

	out, err := EnsureStartupMigration(ctx, StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   fifoConfig,
		Timeout:      2 * time.Second,
		RunPython: func(context.Context, []string) error {
			t.Fatal("empty jobsDir with FIFO config/marker should skip as no_candidates without spawning Python")
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration with FIFO config/marker failed: %v", err)
	}
	if out.RanPython || out.Skipped != "no_candidates" {
		t.Fatalf("expected no_candidates skip, got %+v", out)
	}
	if elapsed := time.Since(start); elapsed > 1*time.Second {
		t.Fatalf("FIFO rejection took too long (%v); should reject before open", elapsed)
	}
}

func TestEnsureStartupMigrationFIFOConfigWithCandidateOmitsConfigAndMigrates(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}

	// Real FIFO with no writer at config.toml: opening without O_NONBLOCK or forwarding
	// --config to a blocking reader would hang until timeout.
	fifoConfig := filepath.Join(ws, "config.toml")
	if err := syscall.Mkfifo(fifoConfig, 0o600); err != nil {
		t.Fatalf("mkfifo config.toml: %v", err)
	}

	// Plant a real legacy migration candidate so EnsureStartupMigration MUST spawn Python.
	jobID := "20260301-100001-cov001"
	jobFile := filepath.Join(jobsDir, jobID+".json")
	writeJSONFixture(
		t,
		jobFile,
		legacyCoverageJobRecord(jobID, legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "sample.bam"), 30.0, 99.0),
	)

	// 1. Verify Go omits --config from Python args and returns within milliseconds.
	stubStart := time.Now()
	var capturedArgs []string
	stubOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   fifoConfig,
		Timeout:      2 * time.Second,
		RunPython: func(_ context.Context, args []string) error {
			capturedArgs = append([]string(nil), args...)
			return nil
		},
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration(stub) with FIFO config failed: %v", err)
	}
	if !stubOut.RanPython {
		t.Fatalf("expected legacy candidate to invoke Python, got %+v", stubOut)
	}
	if slices.Contains(capturedArgs, "--config") || slices.Contains(capturedArgs, fifoConfig) {
		t.Fatalf("rejected FIFO config must NOT be forwarded to Python, got args=%v", capturedArgs)
	}
	if elapsed := time.Since(stubStart); elapsed > 1*time.Second {
		t.Fatalf("EnsureStartupMigration(stub) with FIFO config took too long (%v)", elapsed)
	}

	// 2. End-to-end with real Python: migrates the candidate cleanly without hanging.
	e2eOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   fifoConfig,
		Executable:   pyExec,
		Timeout:      8 * time.Second,
	})
	if err != nil {
		t.Fatalf("EnsureStartupMigration(real Python) with FIFO config failed: %v (stderr=%s)", err, e2eOut.Stderr)
	}
	if !e2eOut.RanPython {
		t.Fatalf("expected real Python migration to run, got %+v", e2eOut)
	}
	rec, err := ReadRecord(jobFile)
	if err != nil {
		t.Fatalf("ReadRecord after FIFO-config migration: %v", err)
	}
	if rec.Op != CoverageOp {
		t.Fatalf("expected migrated op %q, got %q", CoverageOp, rec.Op)
	}
}

func TestEnsureStartupMigrationRejectsSymlinkConfigConsistently(t *testing.T) {
	pyExec := findRepoPythonForMigrationTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}

	linkedOutDir := filepath.Join(t.TempDir(), "linked_outdir")
	linkedManifest := filepath.Join(linkedOutDir, "legacy.manifest.json")
	writeJSONFixture(t, linkedManifest, map[string]any{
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

	realCfg := filepath.Join(ws, "real-config.toml")
	if err := os.WriteFile(realCfg, []byte("output_directory = "+jsonString(linkedOutDir)+"\n"), 0o600); err != nil {
		t.Fatalf("write real config: %v", err)
	}
	symlinkCfg := filepath.Join(ws, "symlink-config.toml")
	if err := os.Symlink(realCfg, symlinkCfg); err != nil {
		t.Fatalf("symlink config: %v", err)
	}

	// 1. Go readMigrationConfig rejects symlinked config consistently with marker files.
	roots, excludes, usable, err := readMigrationConfig(context.Background(), symlinkCfg)
	if err != nil || usable || len(roots) != 0 || len(excludes) != 0 {
		t.Fatalf("readMigrationConfig(symlink): got roots=%v excludes=%v usable=%v err=%v", roots, excludes, usable, err)
	}

	// 2. Empty workspace with symlinked config referencing linkedOutDir skips without reading it.
	skipOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   symlinkCfg,
		Timeout:      2 * time.Second,
		RunPython: func(context.Context, []string) error {
			t.Fatal("symlinked config must not contribute discovery roots or spawn Python")
			return nil
		},
	})
	if err != nil || skipOut.RanPython || skipOut.Skipped != "no_candidates" {
		t.Fatalf("expected no_candidates for empty jobsDir + symlinked config, got out=%+v err=%v", skipOut, err)
	}

	// 3. With a legacy candidate in jobsDir, Go omits --config and neither Go nor Python reads symlinkCfg.
	jobID := "20260301-100002-cov002"
	jobFile := filepath.Join(jobsDir, jobID+".json")
	writeJSONFixture(
		t,
		jobFile,
		legacyCoverageJobRecord(jobID, legacyOp("info:coverage-sample"), legacyCmd("info:coverage-sample"), filepath.Join(ws, "sample.bam"), 30.0, 99.0),
	)

	var capturedArgs []string
	stubOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   symlinkCfg,
		Timeout:      2 * time.Second,
		RunPython: func(_ context.Context, args []string) error {
			capturedArgs = append([]string(nil), args...)
			return nil
		},
	})
	if err != nil || !stubOut.RanPython {
		t.Fatalf("EnsureStartupMigration(stub) with symlink config: out=%+v err=%v", stubOut, err)
	}
	if slices.Contains(capturedArgs, "--config") || slices.Contains(capturedArgs, symlinkCfg) {
		t.Fatalf("symlinked config must NOT be forwarded to Python, got args=%v", capturedArgs)
	}

	e2eOut, err := EnsureStartupMigration(context.Background(), StartupMigrationOptions{
		JobsDir:      jobsDir,
		WorkspaceDir: ws,
		ConfigPath:   symlinkCfg,
		Executable:   pyExec,
		Timeout:      8 * time.Second,
	})
	if err != nil || !e2eOut.RanPython {
		t.Fatalf("EnsureStartupMigration(real Python) with symlink config: out=%+v err=%v stderr=%s", e2eOut, err, e2eOut.Stderr)
	}
	rec, err := ReadRecord(jobFile)
	if err != nil {
		t.Fatalf("ReadRecord after symlink-config migration: %v", err)
	}
	if rec.Op != CoverageOp {
		t.Fatalf("expected migrated op %q, got %q", CoverageOp, rec.Op)
	}
	rawLinked, err := os.ReadFile(linkedManifest)
	if err != nil {
		t.Fatalf("read linkedManifest: %v", err)
	}
	if !strings.Contains(string(rawLinked), "\""+legacyCmd("info:calculate-coverage")+"\"") {
		t.Fatalf("linkedOutDir referenced only via symlinked config must NOT be migrated, got: %s", string(rawLinked))
	}
}
