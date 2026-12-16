//go:build !windows

package runner

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/hts"
)

func TestManifestRejectsSymlinkAndOnlineOnly(t *testing.T) {
	t.Parallel()
	outside := t.TempDir()
	secretPage := filepath.Join(outside, "p1.json")
	if err := os.WriteFile(secretPage, []byte(`{"id":"p1","sections":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}

	// 1. Symlinked manifest.json escaping bundle root MUST be rejected.
	bundle1 := t.TempDir()
	outsideManifest := filepath.Join(outside, "manifest.json")
	if err := os.WriteFile(outsideManifest, []byte(`{"id":"x","pages":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideManifest, filepath.Join(bundle1, "manifest.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadManifestFromRoot(bundle1); !errors.Is(err, confined.ErrSymlink) {
		t.Fatalf("expected ErrSymlink for symlinked manifest.json, got %v", err)
	}

	// 2. Symlinked page file inside pages/ MUST be rejected.
	bundle2 := t.TempDir()
	if err := os.MkdirAll(filepath.Join(bundle2, "pages"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundle2, "manifest.json"), []byte(`{"id":"x","pages":["p1.json"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secretPage, filepath.Join(bundle2, "pages", "p1.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadManifestFromRoot(bundle2); !errors.Is(err, confined.ErrSymlink) {
		t.Fatalf("expected ErrSymlink for symlinked pages/p1.json, got %v", err)
	}

	// 3. Symlinked pages/ directory MUST be rejected.
	bundle3 := t.TempDir()
	if err := os.WriteFile(filepath.Join(bundle3, "manifest.json"), []byte(`{"id":"x","pages":["p1.json"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(bundle3, "pages")); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadManifestFromRoot(bundle3); !errors.Is(err, confined.ErrSymlink) {
		t.Fatalf("expected ErrSymlink for symlinked pages/ dir, got %v", err)
	}

	// 4. Online-only manifest.json MUST fail closed before opening content.
	bundle4 := t.TempDir()
	if err := os.WriteFile(filepath.Join(bundle4, "manifest.json"), []byte(`{"id":"x","pages":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := LoadManifestFromRootWithOptions(context.Background(), bundle4, func(_ context.Context, _ string) (bool, error) {
		return true, nil
	})
	if !errors.Is(err, confined.ErrOnlineOnly) {
		t.Fatalf("expected ErrOnlineOnly for dataless manifest.json, got %v", err)
	}
}

func TestFileStateAndSniffRejectFIFOWithoutBlocking(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	fifos := []string{
		filepath.Join(dir, "pipe.sam"),
		filepath.Join(dir, "pipe.vcf"),
		filepath.Join(dir, "pipe.vcf.gz"),
		filepath.Join(dir, "pipe.bam"),
	}
	for _, p := range fifos {
		if err := syscall.Mkfifo(p, 0o600); err != nil {
			t.Fatalf("mkfifo %s: %v", p, err)
		}
	}

	done := make(chan struct{})
	go func() {
		defer close(done)
		vals, err := FileStateValues(context.Background(), CommandContext{
			BundleRootPath: dir,
			FieldValues: map[string]any{
				"f1": fifos[0],
				"f2": fifos[1],
				"f3": fifos[2],
				"f4": fifos[3],
			},
		}, dir, nil)
		if err != nil {
			t.Errorf("FileStateValues on FIFOs returned error: %v", err)
		}
		if vals["f1.isSorted"] != "false" || vals["f2.isGvcf"] != "false" || vals["f3.isBgzf"] != "false" {
			t.Errorf("unexpected FIFO file state: %+v", vals)
		}
		for _, p := range fifos {
			if _, err := hts.SniffFile(p); !errors.Is(err, confined.ErrNotRegular) {
				t.Errorf("expected ErrNotRegular sniffing FIFO %s, got %v", p, err)
			}
		}
	}()

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("FileStateValues / hts.SniffFile hung on named pipe (FIFO)")
	}
}

func TestLiveChildClosedOutputStaysTrackedUntilExit(t *testing.T) {
	t.Parallel()
	pm := NewProcessManager(ProcessManagerOptions{
		TerminationGrace: 200 * time.Millisecond,
	})
	// Child immediately closes stdout & stderr (redirecting to /dev/null) and stays alive.
	handle, err := pm.Start(context.Background(), "/bin/sh", []string{"-c", "exec >/dev/null 2>&1; sleep 30"}, RunOptions{})
	if err != nil {
		t.Fatalf("Start: %v", err)
	}

	// Wait long enough for pipe EOF goroutines to finish completely.
	time.Sleep(150 * time.Millisecond)

	select {
	case <-handle.Exited():
		t.Fatal("handle.Exited() closed on pipe EOF while child process is still alive!")
	default:
	}
	if got := pm.ActiveCount(); got != 1 {
		t.Fatalf("expected live child with closed output to remain tracked (ActiveCount=1), got %d", got)
	}

	// TerminateAll MUST still see and kill the live child.
	stopCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := pm.TerminateAll(stopCtx); err != nil {
		t.Fatalf("TerminateAll: %v", err)
	}

	select {
	case <-handle.Exited():
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for handle.Exited() after TerminateAll")
	}
	if got := pm.ActiveCount(); got != 0 {
		t.Fatalf("expected ActiveCount=0 after TerminateAll, got %d", got)
	}
}

func TestDataSourceRejectsOnlineOnlyInput(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	scriptsDir := filepath.Join(dir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	scriptPath := filepath.Join(scriptsDir, "ds.sh")
	if err := os.WriteFile(scriptPath, []byte("#!/bin/sh\necho '{\"ok\":true}'\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	cloudFile := filepath.Join(dir, "cloud.bam")
	if err := os.WriteFile(cloudFile, []byte("placeholder"), 0o600); err != nil {
		t.Fatal(err)
	}

	pm := NewProcessManager(ProcessManagerOptions{})
	_, err := RunDataSource(context.Background(), &DataSourceSpec{
		Path:      "scripts/ds.sh",
		Arguments: []string{"--input", "{{bam_path}}"},
	}, CommandContext{
		BundleRootPath: dir,
		FieldValues:    map[string]any{"bam_path": cloudFile},
	}, dir, pm, DataSourceOptions{
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(cloudFile), nil
		},
	})
	if !errors.Is(err, ErrOnlineOnlyInput) {
		t.Fatalf("expected RunDataSource to reject online-only input with ErrOnlineOnlyInput, got %v", err)
	}
}
