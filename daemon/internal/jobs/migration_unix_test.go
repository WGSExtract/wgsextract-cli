//go:build !windows

package jobs

import (
	"context"
	"os"
	"path/filepath"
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
	roots, excludes, err := readMigrationConfig(ctx, fifoConfig)
	if err != nil || len(roots) != 0 || len(excludes) != 0 {
		t.Fatalf("readMigrationConfig(fifo): got roots=%v excludes=%v err=%v", roots, excludes, err)
	}
	roots, excludes, err = readMigrationConfig(ctx, fifoSymlink)
	if err != nil || len(roots) != 0 || len(excludes) != 0 {
		t.Fatalf("readMigrationConfig(symlink->fifo): got roots=%v excludes=%v err=%v", roots, excludes, err)
	}
	ok, err := isMigrationMarkerCurrent(ctx, fifoMarker, []string{jobsDir})
	if err != nil || ok {
		t.Fatalf("isMigrationMarkerCurrent(fifo): expected (false, nil), got (%v, %v)", ok, err)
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
