//go:build darwin

package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

// Regression test for Astra Round-3 Finding 4 (P1): Darwin mount-table discovery failures
// MUST propagate an error (never silently fall back to an empty table that classifies
// network storage as local) and MUST cause SuggestPreviewSnapshot to fail closed without
// traversing or touching library roots or registry files.
func TestDarwinMountDiscoveryFailureFailsClosedInSuggestPreview(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	regPath := filepath.Join(tmp, "state", "library.json")
	if err := os.MkdirAll(filepath.Dir(regPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(regPath, []byte(`{"visibility":{}}`), 0o600); err != nil {
		t.Fatal(err)
	}

	t.Run("MountCommandError", func(t *testing.T) {
		orig := runDarwinMount
		sentinel := errors.New("simulated /sbin/mount failure")
		runDarwinMount = func(_ context.Context) ([]byte, error) {
			return nil, sentinel
		}
		t.Cleanup(func() { runDarwinMount = orig })

		if sc, err := NewStorageClassifier(context.Background()); err == nil || sc != nil || !errors.Is(err, sentinel) {
			t.Fatalf("expected NewStorageClassifier to propagate %v, got sc=%v err=%v", sentinel, sc, err)
		}
		if res, err := ClassifyStoragePaths(context.Background(), []string{libRoot}); err == nil || res != nil || !errors.Is(err, sentinel) {
			t.Fatalf("expected ClassifyStoragePaths to propagate %v, got res=%v err=%v", sentinel, res, err)
		}

		onlineChecks := 0
		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: regPath,
			IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
				onlineChecks++
				return false, nil
			},
		})
		preview, err := svc.SuggestPreviewSnapshot(context.Background())
		if err == nil || !errors.Is(err, sentinel) {
			t.Fatalf("expected SuggestPreviewSnapshot to fail closed with %v, got preview=%+v err=%v", sentinel, preview, err)
		}
		if preview != nil {
			t.Fatalf("expected nil preview on mount-discovery failure, got %+v", preview)
		}
		if onlineChecks != 0 {
			t.Fatalf("SuggestPreviewSnapshot must not inspect files when mount discovery fails, got %d checks", onlineChecks)
		}
	})

	t.Run("EmptyMountOutputFailsClosed", func(t *testing.T) {
		orig := runDarwinMount
		runDarwinMount = func(_ context.Context) ([]byte, error) {
			return []byte(""), nil
		}
		t.Cleanup(func() { runDarwinMount = orig })

		if sc, err := NewStorageClassifier(context.Background()); err == nil || sc != nil {
			t.Fatalf("expected NewStorageClassifier error on empty mount output, got sc=%v err=%v", sc, err)
		}

		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: regPath,
		})
		preview, err := svc.SuggestPreviewSnapshot(context.Background())
		if err == nil || preview != nil {
			t.Fatalf("expected SuggestPreviewSnapshot to fail closed on empty mount output, got preview=%+v err=%v", preview, err)
		}
	})

	t.Run("UnmatchedMountEntryFailsClosed", func(t *testing.T) {
		sc := &StorageClassifier{mounts: map[string]string{"/dev": "devfs"}}
		kind, err := sc.Classify(context.Background(), "/Volumes/NAS/library")
		if err == nil || kind != "" {
			t.Fatalf("expected error for path with no matching mount entry, got kind=%q err=%v", kind, err)
		}
	})
}
