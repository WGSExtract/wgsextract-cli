package library

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"testing"
	"time"
)

func TestDiskCacheColdRestartSkipsHeaderAndFingerprintReinspection(t *testing.T) {
	root := realTempDir(t)
	cacheDir := realTempDir(t)

	aliceDir := filepath.Join(root, "Alice")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	writeFile(t, bamPath, bam)

	// Add a valid sample-workspace.json referencing alice.bam so wgse-fp1 fingerprinting runs.
	wsJSON := `{"schema":1,"files":{"alice.bam":{"sex":{"value":"Female","method":"chrX","confidence":"high","declared":false}}}}`
	writeFile(t, filepath.Join(aliceDir, WorkspaceFileName), []byte(wsJSON))

	var firstFP string
	coverageLookup := func(
		ctx context.Context,
		targets []CoverageFileTarget,
		fingerprint func(path string, stamp FileStamp) string,
	) map[string]*CoverageSummary {
		out := make(map[string]*CoverageSummary)
		for _, tgt := range targets {
			fp := fingerprint(tgt.Path, tgt.Stamp)
			if fp != "" && firstFP == "" {
				firstFP = fp
			}
			depth := 30.5
			out[tgt.FileID] = &CoverageSummary{
				JobID:     "job-cov-1",
				Scope:     "whole_file",
				MeanDepth: &depth,
			}
		}
		return out
	}

	opts := Options{
		AllowedRoots: []string{root},
		CacheDir:     cacheDir,
	}

	svc1 := NewService(opts)
	snap1, err := svc1.Snapshot(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  coverageLookup,
	})
	if err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if len(snap1.People) != 1 || len(snap1.People[0].Files) != 1 {
		t.Fatalf("unexpected snap1: %+v", snap1.People)
	}
	if firstFP == "" {
		t.Fatal("expected non-empty wgse-fp1 fingerprint on initial scan")
	}
	st1 := svc1.Stats()
	if st1.HeaderCacheMisses == 0 {
		t.Fatalf("expected initial cold HeaderCacheMisses > 0, got %+v", st1)
	}
	if st1.FingerprintCacheMisses == 0 {
		t.Fatalf("expected initial cold FingerprintCacheMisses > 0, got %+v", st1)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// Verify cache file exists strictly inside cacheDir with 0600 permissions, never inside library root.
	cachePath := filepath.Join(cacheDir, DiskCacheFilename)
	info, err := os.Stat(cachePath)
	if err != nil {
		t.Fatalf("expected disk cache at %s: %v", cachePath, err)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
		t.Fatalf("expected 0600 permissions on disk cache, got %o", info.Mode().Perm())
	}
	if _, err := os.Stat(filepath.Join(root, DiskCacheFilename)); !os.IsNotExist(err) {
		t.Fatalf("disk cache must never be written inside library root: %v", err)
	}

	// Simulate cold daemon restart: brand-new Service pointing at the same CacheDir.
	var secondFP string
	coverageLookup2 := func(
		ctx context.Context,
		targets []CoverageFileTarget,
		fingerprint func(path string, stamp FileStamp) string,
	) map[string]*CoverageSummary {
		out := make(map[string]*CoverageSummary)
		for _, tgt := range targets {
			fp := fingerprint(tgt.Path, tgt.Stamp)
			if fp != "" && secondFP == "" {
				secondFP = fp
			}
		}
		return out
	}

	svc2 := NewService(opts)
	defer func() { _ = svc2.Close() }()

	// Stage 1: stale_ok=true returns the SSD-warmed snapshot immediately with desktop selections intact.
	staleSnap, isStale, err := svc2.SnapshotWithStale(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  coverageLookup2,
	}, true)
	if err != nil {
		t.Fatalf("svc2 SnapshotWithStale: %v", err)
	}
	if !isStale {
		t.Fatal("expected stale=true from SSD-warmed cache on cold restart")
	}
	if len(staleSnap.People) != 1 || staleSnap.People[0].Name != "Alice" || len(staleSnap.People[0].Files) != 1 {
		t.Fatalf("unexpected staleSnap: %+v", staleSnap.People)
	}
	if staleSnap.People[0].Files[0].Selection == nil {
		t.Fatalf("expected desktop selection preserved on SSD-warmed stale snapshot: %+v", staleSnap.People[0].Files[0])
	}

	// Stage 2: fresh Snapshot re-walks disk using SSD-warmed header & fingerprint caches -> ZERO misses!
	freshSnap, err := svc2.Snapshot(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  coverageLookup2,
	})
	if err != nil {
		t.Fatalf("svc2 fresh Snapshot: %v", err)
	}
	if len(freshSnap.People) != 1 || len(freshSnap.People[0].Files) != 1 {
		t.Fatalf("unexpected freshSnap: %+v", freshSnap.People)
	}
	if secondFP != firstFP {
		t.Fatalf("expected preserved wgse-fp1 fingerprint %q across restart, got %q", firstFP, secondFP)
	}
	st2 := svc2.Stats()
	if st2.HeaderCacheHits == 0 || st2.HeaderCacheMisses != 0 {
		t.Fatalf("expected HeaderCacheHits > 0 and HeaderCacheMisses == 0 after restart, got %+v", st2)
	}
	if st2.FingerprintCacheHits == 0 || st2.FingerprintCacheMisses != 0 {
		t.Fatalf("expected FingerprintCacheHits > 0 and FingerprintCacheMisses == 0 after restart, got %+v", st2)
	}
}

func TestDiskCacheFileModificationInvalidatesStamp(t *testing.T) {
	root := realTempDir(t)
	cacheDir := realTempDir(t)

	aliceDir := filepath.Join(root, "Alice")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	bam38 := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	writeFile(t, bamPath, bam38)

	opts := Options{
		AllowedRoots: []string{root},
		CacheDir:     cacheDir,
	}

	svc1 := NewService(opts)
	snap1, err := svc1.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if snap1.People[0].Files[0].Build != "hg38" {
		t.Fatalf("expected hg38, got %q", snap1.People[0].Files[0].Build)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// Replace alice.bam with an hg19 BAM and bump mtime so FileStamp changes.
	bam37 := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n@SQ\tSN:chr2\tLN:243199373\n")
	writeFile(t, bamPath, bam37)
	future := time.Now().Add(4 * time.Second)
	_ = os.Chtimes(bamPath, future, future)

	svc2 := NewService(opts)
	defer func() { _ = svc2.Close() }()

	snap2, err := svc2.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("svc2 Snapshot: %v", err)
	}
	if snap2.People[0].Files[0].Build != "hg19" {
		t.Fatalf("expected modified file to re-inspect as hg19, got %q", snap2.People[0].Files[0].Build)
	}
	st2 := svc2.Stats()
	if st2.HeaderCacheMisses != 1 {
		t.Fatalf("expected 1 HeaderCacheMiss for modified file, got %+v", st2)
	}
}

func TestDiskCacheFailsOpenOnCorruptOversizedVersionMismatchAndSymlink(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	writeFile(t, filepath.Join(aliceDir, "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))

	t.Run("CorruptJSON", func(t *testing.T) {
		cacheDir := realTempDir(t)
		writeFile(t, filepath.Join(cacheDir, DiskCacheFilename), []byte("{corrupt json"))
		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: cacheDir})
		defer func() { _ = svc.Close() }()
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil || len(snap.People) != 1 {
			t.Fatalf("expected fail-open on corrupt cache, got err=%v people=%d", err, len(snap.People))
		}
	})

	t.Run("SchemaMismatch", func(t *testing.T) {
		cacheDir := realTempDir(t)
		raw, _ := json.Marshal(map[string]any{"version": 999, "headers": []any{}})
		writeFile(t, filepath.Join(cacheDir, DiskCacheFilename), raw)
		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: cacheDir})
		defer func() { _ = svc.Close() }()
		snap, isStale, err := svc.SnapshotWithStale(context.Background(), SnapshotOptions{}, true)
		if err != nil || isStale || len(snap.People) != 1 {
			t.Fatalf("expected schema-mismatched cache ignored (stale=false), got err=%v stale=%v people=%d", err, isStale, len(snap.People))
		}
	})

	t.Run("OversizedFile", func(t *testing.T) {
		cacheDir := realTempDir(t)
		oversized := make([]byte, maxDiskCacheBytes+1024)
		for i := range oversized {
			oversized[i] = ' '
		}
		writeFile(t, filepath.Join(cacheDir, DiskCacheFilename), oversized)
		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: cacheDir})
		defer func() { _ = svc.Close() }()
		snap, isStale, err := svc.SnapshotWithStale(context.Background(), SnapshotOptions{}, true)
		if err != nil || isStale || len(snap.People) != 1 {
			t.Fatalf("expected oversized cache ignored fail-open, got err=%v stale=%v people=%d", err, isStale, len(snap.People))
		}
	})

	t.Run("SymlinkRefused", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("symlink creation requires elevated privileges on Windows")
		}
		cacheDir := realTempDir(t)
		outsideDir := realTempDir(t)
		sentinel := filepath.Join(outsideDir, "sentinel.txt")
		writeFile(t, sentinel, []byte("DO_NOT_OVERWRITE"))
		if err := os.Symlink(sentinel, filepath.Join(cacheDir, DiskCacheFilename)); err != nil {
			t.Fatalf("symlink: %v", err)
		}

		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: cacheDir})
		snap, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil || len(snap.People) != 1 {
			t.Fatalf("expected Snapshot to succeed despite symlink cache path, got err=%v", err)
		}
		_ = svc.Close()

		got, err := os.ReadFile(sentinel)
		if err != nil {
			t.Fatalf("read sentinel: %v", err)
		}
		if string(got) != "DO_NOT_OVERWRITE" {
			t.Fatalf("symlink target was clobbered: got %q", string(got))
		}
	})

	t.Run("NeverWritesInsideAllowedRoots", func(t *testing.T) {
		nestedCacheDir := filepath.Join(root, "state_inside_root")
		if err := os.MkdirAll(nestedCacheDir, 0o700); err != nil {
			t.Fatal(err)
		}
		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: nestedCacheDir})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		if err := svc.Close(); err != nil {
			t.Fatalf("Close: %v", err)
		}
		if _, err := os.Stat(filepath.Join(nestedCacheDir, DiskCacheFilename)); !os.IsNotExist(err) {
			t.Fatalf("cache file must never be created inside AllowedRoots, stat err=%v", err)
		}
	})
}

func TestDiskCacheScopeMismatchAndParallelWalkAndCoalescing(t *testing.T) {
	root1 := realTempDir(t)
	root2 := realTempDir(t)
	cacheDir := realTempDir(t)

	bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	// Populate 8 sibling person directories to exercise bounded parallel directory walk.
	for i := 0; i < 8; i++ {
		pdir := filepath.Join(root1, fmt.Sprintf("Person_%02d", i))
		writeFile(t, filepath.Join(pdir, fmt.Sprintf("p%02d.bam", i)), bam)
	}
	writeFile(t, filepath.Join(root2, "Zara", "zara.bam"), bam)

	svc1 := NewService(Options{AllowedRoots: []string{root1}, CacheDir: cacheDir})
	snap1, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if len(snap1.People) != 8 {
		t.Fatalf("expected 8 people from parallel walk, got %d", len(snap1.People))
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// Restart with DIFFERENT AllowedRoots -> stale_ok MUST NOT serve root1-only cached snapshot.
	svc2 := NewService(Options{AllowedRoots: []string{root1, root2}, CacheDir: cacheDir})
	defer func() { _ = svc2.Close() }()
	snap2, isStale, err := svc2.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true)
	if err != nil {
		t.Fatalf("svc2 SnapshotWithStale: %v", err)
	}
	if isStale {
		t.Fatal("expected stale=false when AllowedRoots changed from cached snapshot scope")
	}
	if len(snap2.People) != 9 {
		t.Fatalf("expected 9 people across root1+root2, got %d", len(snap2.People))
	}

	// Verify concurrent Snapshot calls coalesce cleanly without racing.
	svc2.Invalidate()
	const callers = 6
	var wg sync.WaitGroup
	errs := make([]error, callers)
	counts := make([]int, callers)
	for i := 0; i < callers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			lib, serr := svc2.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			errs[idx] = serr
			if lib != nil {
				counts[idx] = len(lib.People)
			}
		}(i)
	}
	wg.Wait()
	for i := 0; i < callers; i++ {
		if errs[i] != nil || counts[i] != 9 {
			t.Fatalf("caller %d: err=%v people=%d", i, errs[i], counts[i])
		}
	}
}
