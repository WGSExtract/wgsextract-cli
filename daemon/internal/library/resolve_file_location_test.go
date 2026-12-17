package library

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestResolveFileLocationFastPathSkipsUnrelatedFilesAndScanLock(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	stateDir := filepath.Join(tmp, "state")
	aliceDir := filepath.Join(libRoot, "Alice")
	bobDir := filepath.Join(libRoot, "Bob")
	for _, d := range []string{aliceDir, bobDir, stateDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	aliceFile := filepath.Join(aliceDir, "alice.vcf")
	bobFile := filepath.Join(bobDir, "bob.vcf")
	if err := os.WriteFile(aliceFile, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(bobFile, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}

	var mu sync.Mutex
	var checkedPaths []string
	recording := false
	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: filepath.Join(stateDir, "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			mu.Lock()
			if recording {
				checkedPaths = append(checkedPaths, p)
			}
			mu.Unlock()
			return false, nil
		},
	})

	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("initial Snapshot: %v", err)
	}
	var aliceID string
	for _, p := range snap.People {
		for _, f := range p.Files {
			if f.Name == "alice.vcf" {
				aliceID = f.ID
			}
		}
	}
	if aliceID == "" {
		t.Fatalf("alice.vcf not found in snapshot: %+v", snap.People)
	}

	before := svc.Stats()
	mu.Lock()
	recording = true
	checkedPaths = nil
	mu.Unlock()

	// Hold scanMu in another goroutine to prove single-file fast-path lookup never blocks on scanMu.
	svc.scanMu.Lock()
	done := make(chan struct{})
	var resolved *ResolvedFile
	var rerr error
	go func() {
		defer close(done)
		resolved, rerr = svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{IncludeUnlisted: true})
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		svc.scanMu.Unlock()
		t.Fatal("ResolveFileLocation blocked on scanMu despite valid cached entry")
	}
	svc.scanMu.Unlock()

	if rerr != nil {
		t.Fatalf("ResolveFileLocation: %v", rerr)
	}
	if resolved == nil || resolved.Location != aliceFile {
		t.Fatalf("unexpected resolved file: %+v", resolved)
	}

	after := svc.Stats()
	if after.FileResolveHits != before.FileResolveHits+1 {
		t.Fatalf("expected FileResolveHits=%d, got %d", before.FileResolveHits+1, after.FileResolveHits)
	}
	if after.SnapshotHits != before.SnapshotHits || after.SnapshotMisses != before.SnapshotMisses {
		t.Fatalf("fast path must not trigger full snapshot validation: before=%+v after=%+v", before, after)
	}

	mu.Lock()
	seen := append([]string(nil), checkedPaths...)
	mu.Unlock()
	for _, p := range seen {
		if strings.Contains(p, "bob.vcf") || strings.Contains(p, "Bob") {
			t.Fatalf("single-file lookup must not inspect unrelated Bob files, inspected=%v", seen)
		}
	}
}

func TestResolveFileLocationFastPathFallsBackOnFileOrRegistryChange(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	stateDir := filepath.Join(tmp, "state")
	aliceDir := filepath.Join(libRoot, "Alice")
	for _, d := range []string{aliceDir, stateDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	aliceFile := filepath.Join(aliceDir, "alice.vcf")
	if err := os.WriteFile(aliceFile, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	regPath := filepath.Join(stateDir, "library.json")

	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: regPath,
	})

	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(snap.People) != 1 || len(snap.People[0].Files) != 1 {
		t.Fatalf("initial Snapshot: err=%v snap=%+v", err, snap)
	}
	aliceID := snap.People[0].Files[0].ID

	// 1. Modify target file content (different size/stamp) -> must fall back and report new size.
	updated := append(append([]byte(nil), vcfHeader...), []byte("chr1\t100\t.\tA\tG\t50\tPASS\t.\n")...)
	if err := os.WriteFile(aliceFile, updated, 0o600); err != nil {
		t.Fatal(err)
	}
	missesBefore := svc.Stats().SnapshotMisses
	rf, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("ResolveFileLocation after edit: %v", err)
	}
	if rf == nil || rf.SizeBytes != int64(len(updated)) {
		t.Fatalf("expected updated size %d, got %+v", len(updated), rf)
	}
	if svc.Stats().SnapshotMisses <= missesBefore {
		t.Fatalf("expected fallback rescan after file stamp change, misses=%d -> %d", missesBefore, svc.Stats().SnapshotMisses)
	}

	// 2. Write library.json hiding aliceID externally -> RedactRemote must fall back and withhold it.
	regDoc := map[string]any{
		"revision": "rev-hide-alice",
		"visibility": map[string]any{
			aliceID: map[string]any{"hidden": true},
		},
	}
	regBytes, err := json.Marshal(regDoc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(regPath, regBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	rfRemote, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("ResolveFileLocation remote after hide: %v", err)
	}
	if rfRemote != nil {
		t.Fatalf("expected hidden file to be withheld on RedactRemote, got %+v", rfRemote)
	}

	// 3. Delete target file -> must fall back and return nil.
	if err := os.Remove(aliceFile); err != nil {
		t.Fatal(err)
	}
	rfDeleted, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("ResolveFileLocation after delete: %v", err)
	}
	if rfDeleted != nil {
		t.Fatalf("expected nil after deleting target file, got %+v", rfDeleted)
	}
}
