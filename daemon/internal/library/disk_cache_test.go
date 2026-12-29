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
	useSettledObservationClock(svc1)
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

	t.Run("SymlinkAncestorRefused", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("symlink creation requires elevated privileges on Windows")
		}
		baseDir := realTempDir(t)
		outsideDir := realTempDir(t)
		linkAncestor := filepath.Join(baseDir, "link_ancestor")
		if err := os.Symlink(outsideDir, linkAncestor); err != nil {
			t.Fatalf("symlink ancestor: %v", err)
		}
		nestedCache := filepath.Join(linkAncestor, "nested", "cache")

		svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: nestedCache})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		_ = svc.Close()

		if _, err := os.Stat(filepath.Join(outsideDir, "nested")); !os.IsNotExist(err) {
			t.Fatalf("symlink ancestor was traversed to create nested cache dir: stat err=%v", err)
		}
	})

	t.Run("AliasedProtectedRootRefused", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("symlink creation requires elevated privileges on Windows")
		}
		realRoot := realTempDir(t)
		aliasParent := realTempDir(t)
		aliasRoot := filepath.Join(aliasParent, "alias_genomes")
		if err := os.Symlink(realRoot, aliasRoot); err != nil {
			t.Fatalf("symlink aliasRoot: %v", err)
		}
		writeFile(t, filepath.Join(realRoot, "Alice", "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))

		// CacheDir points inside realRoot via its real path while AllowedRoots uses aliasRoot:
		// per-step os.SameFile verification inside openSafeCacheDir MUST refuse BEFORE creating nested dirs!
		nestedCache := filepath.Join(realRoot, "should_not_exist", "cache")
		svc := NewService(Options{AllowedRoots: []string{aliasRoot}, CacheDir: nestedCache})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		_ = svc.Close()

		if _, err := os.Stat(filepath.Join(realRoot, "should_not_exist")); !os.IsNotExist(err) {
			t.Fatalf("cache directory was created inside aliased protected root: stat err=%v", err)
		}
	})

	t.Run("MissingAliasedProtectedRootRefused", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("symlink creation requires elevated privileges on Windows")
		}
		realBase := realTempDir(t)
		aliasParent := realTempDir(t)
		aliasBase := filepath.Join(aliasParent, "alias_base")
		if err := os.Symlink(realBase, aliasBase); err != nil {
			t.Fatalf("symlink aliasBase: %v", err)
		}

		// Protected root alias/future does NOT yet exist; cache path real/future/cache MUST be
		// refused with ZERO directories created under real/future (tested directly and via Service).
		missingProtectedRoot := filepath.Join(aliasBase, "future")
		cacheInsideMissing := filepath.Join(realBase, "future", "cache")

		if fd, err := openSafeCacheDir(cacheInsideMissing, []string{missingProtectedRoot}, true); err == nil {
			_ = fd.Close()
			t.Fatal("openSafeCacheDir must refuse creating cache inside missing aliased protected root")
		}
		if _, err := os.Stat(filepath.Join(realBase, "future")); !os.IsNotExist(err) {
			t.Fatalf("openSafeCacheDir created directory inside missing aliased protected root: stat err=%v", err)
		}

		svc := NewService(Options{
			AllowedRoots: []string{root, missingProtectedRoot},
			CacheDir:     cacheInsideMissing,
		})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		_ = svc.Close()

		if _, err := os.Stat(filepath.Join(realBase, "future")); !os.IsNotExist(err) {
			t.Fatalf("Service created directory inside missing aliased protected root: stat err=%v", err)
		}
	})

	t.Run("DanglingSymlinkProtectedRootRefused", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			t.Skip("symlink creation requires elevated privileges on Windows")
		}
		realBase := realTempDir(t)
		aliasParent := realTempDir(t)
		danglingTarget := filepath.Join(realBase, "future")
		danglingAlias := filepath.Join(aliasParent, "dangling_root")
		if err := os.Symlink(danglingTarget, danglingAlias); err != nil {
			t.Fatalf("symlink danglingAlias: %v", err)
		}

		// Protected root is a dangling symlink directly to not-yet-existing real/future.
		// Cache path real/future/cache MUST be refused with real/future remaining absent.
		cacheInsideTarget := filepath.Join(danglingTarget, "cache")
		if fd, err := openSafeCacheDir(cacheInsideTarget, []string{danglingAlias}, true); err == nil {
			_ = fd.Close()
			t.Fatal("openSafeCacheDir must refuse creating cache inside dangling-symlink protected root")
		}
		if _, err := os.Stat(danglingTarget); !os.IsNotExist(err) {
			t.Fatalf("openSafeCacheDir created directory inside dangling-symlink protected root: stat err=%v", err)
		}

		svc := NewService(Options{
			AllowedRoots: []string{root, danglingAlias},
			CacheDir:     cacheInsideTarget,
		})
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		_ = svc.Close()

		if _, err := os.Stat(danglingTarget); !os.IsNotExist(err) {
			t.Fatalf("Service created directory inside dangling-symlink protected root: stat err=%v", err)
		}

		// Symlink loop on a protected root must fail closed (refuse cache creation).
		loopA := filepath.Join(aliasParent, "loop_a")
		loopB := filepath.Join(aliasParent, "loop_b")
		if err := os.Symlink(loopB, loopA); err != nil {
			t.Fatalf("symlink loopA: %v", err)
		}
		if err := os.Symlink(loopA, loopB); err != nil {
			t.Fatalf("symlink loopB: %v", err)
		}
		unrelatedCache := filepath.Join(realTempDir(t), "loop_fail_closed")
		if fd, err := openSafeCacheDir(unrelatedCache, []string{loopA}, true); err == nil {
			_ = fd.Close()
			t.Fatal("openSafeCacheDir must fail closed when protected root contains a symlink loop")
		}
		if _, err := os.Stat(unrelatedCache); !os.IsNotExist(err) {
			t.Fatalf("openSafeCacheDir created dir despite symlink loop in protected root: stat err=%v", err)
		}

		// Symlink whose raw target contains ".." (e.g. symlink_to_sub/../future) must fail
		// closed so lexical Clean cannot misproject away from the real filesystem target.
		dotDotBase := realTempDir(t)
		realNested := filepath.Join(dotDotBase, "nested", "leaf")
		if err := os.MkdirAll(realNested, 0o700); err != nil {
			t.Fatalf("mkdir realNested: %v", err)
		}
		subLink := filepath.Join(aliasParent, "sub_link")
		if err := os.Symlink(realNested, subLink); err != nil {
			t.Fatalf("symlink subLink: %v", err)
		}
		dotDotAlias := filepath.Join(aliasParent, "dotdot_root")
		if err := os.Symlink(subLink+"/../future", dotDotAlias); err != nil {
			t.Fatalf("symlink dotDotAlias: %v", err)
		}
		realDotDotTarget := filepath.Join(dotDotBase, "nested", "future")
		cacheInsideDotDot := filepath.Join(realDotDotTarget, "cache")
		if fd, err := openSafeCacheDir(cacheInsideDotDot, []string{dotDotAlias}, true); err == nil {
			_ = fd.Close()
			t.Fatal("openSafeCacheDir must fail closed when protected root symlink target contains '..'")
		}
		if _, err := os.Stat(realDotDotTarget); !os.IsNotExist(err) {
			t.Fatalf("openSafeCacheDir created dir at real '..' symlink target: stat err=%v", err)
		}

		// Raw configured protected root containing ".." (before normalization) must make
		// cacheDirConfig fail closed (ok=false).
		svcDotDot := NewService(Options{
			AllowedRoots: []string{root, subLink + "/../future"},
			CacheDir:     cacheInsideDotDot,
		})
		if _, _, ok, _ := svcDotDot.cacheDirConfig(); ok {
			t.Fatal("cacheDirConfig must fail closed (ok=false) when raw configured protected root contains '..'")
		}
		_ = svcDotDot.Close()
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

	// Restart with DIFFERENT BrowseRoots -> stale_ok MUST NOT serve warm snapshot.
	svcBrowse := NewService(Options{
		AllowedRoots: []string{root1},
		BrowseRoots:  []string{},
		CacheDir:     cacheDir,
	})
	defer func() { _ = svcBrowse.Close() }()
	if _, isStale, err := svcBrowse.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false when BrowseRoots changed, got err=%v stale=%v", err, isStale)
	}

	// Restart with DIFFERENT ReferenceRoots -> stale_ok MUST NOT serve warm snapshot.
	refDir := realTempDir(t)
	svcRef := NewService(Options{
		AllowedRoots:   []string{root1},
		ReferenceRoots: []string{refDir},
		CacheDir:       cacheDir,
	})
	defer func() { _ = svcRef.Close() }()
	if _, isStale, err := svcRef.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false when ReferenceRoots changed, got err=%v stale=%v", err, isStale)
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

	// Verify concurrent Snapshot calls coalesce onto a SINGLE scan (scans == 1)
	// using an explicit follower admission barrier (no timer sleep).
	svc2.Invalidate()
	const callers = 6
	var scanCountMu sync.Mutex
	scanCount := 0
	scanStarted := make(chan struct{}, 1)
	releaseScan := make(chan struct{})
	followerJoined := make(chan struct{}, callers-1)
	svc2.onScanAndBuildStart = func() {
		scanCountMu.Lock()
		scanCount++
		first := scanCount == 1
		scanCountMu.Unlock()
		if first {
			scanStarted <- struct{}{}
			<-releaseScan
		}
	}
	svc2.onSingleflightJoin = func() {
		followerJoined <- struct{}{}
	}
	defer func() {
		svc2.onScanAndBuildStart = nil
		svc2.onSingleflightJoin = nil
	}()

	var wg sync.WaitGroup
	errs := make([]error, callers)
	counts := make([]int, callers)
	// Launch leader first and wait until it is inside scanAndBuild, then launch all followers.
	wg.Add(1)
	go func() {
		defer wg.Done()
		lib, serr := svc2.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
		errs[0] = serr
		if lib != nil {
			counts[0] = len(lib.People)
		}
	}()
	<-scanStarted
	for i := 1; i < callers; i++ {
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
	// Deterministically wait until every single follower has joined the in-flight scan.
	for i := 1; i < callers; i++ {
		<-followerJoined
	}
	close(releaseScan)
	wg.Wait()

	for i := 0; i < callers; i++ {
		if errs[i] != nil || counts[i] != 9 {
			t.Fatalf("caller %d: err=%v people=%d", i, errs[i], counts[i])
		}
	}
	scanCountMu.Lock()
	gotScans := scanCount
	scanCountMu.Unlock()
	if gotScans != 1 {
		t.Fatalf("expected singleflight scans == 1 across %d concurrent callers, got %d", callers, gotScans)
	}
	if st := svc2.Stats(); st.CoalescedScans != callers-1 {
		t.Fatalf("expected exact CoalescedScans == %d, got %+v", callers-1, st)
	}
}

func TestDiskCacheWarmScopeFingerprintMismatch(t *testing.T) {
	root := realTempDir(t)
	stateDir := realTempDir(t)
	cacheDir := realTempDir(t)

	aliceDir := filepath.Join(root, "Alice")
	writeFile(t, filepath.Join(aliceDir, "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))
	regPath := filepath.Join(stateDir, "library.json")
	writeFile(t, regPath, []byte(`{"revision":"rev-1","people":{},"visibility":{}}`))

	baseOpts := Options{
		AllowedRoots: []string{root},
		RegistryPath: regPath,
		CacheDir:     cacheDir,
		MaxFiles:     100,
	}
	svc1 := NewService(baseOpts)
	if _, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// 1. Restart with lower MaxFiles -> warm snapshot MUST NOT be served.
	lowerOpts := baseOpts
	lowerOpts.MaxFiles = 10
	svcLower := NewService(lowerOpts)
	defer func() { _ = svcLower.Close() }()
	if _, isStale, err := svcLower.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false when MaxFiles decreased, got err=%v stale=%v", err, isStale)
	}

	// 2. Edit library.json at the SAME path -> warm snapshot MUST NOT be served.
	svcWarm := NewService(baseOpts)
	if _, err := svcWarm.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("svcWarm Snapshot: %v", err)
	}
	if err := svcWarm.Close(); err != nil {
		t.Fatalf("svcWarm Close: %v", err)
	}
	writeFile(t, regPath, []byte(`{"revision":"rev-2","people":{},"visibility":{}}`))
	future := time.Now().Add(4 * time.Second)
	_ = os.Chtimes(regPath, future, future)

	svcRegEdited := NewService(baseOpts)
	defer func() { _ = svcRegEdited.Close() }()
	if _, isStale, err := svcRegEdited.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false after same-path registry edit, got err=%v stale=%v", err, isStale)
	}

	// 3. Record lacking scope fingerprint (scope_version == 0) MUST be treated as warm miss.
	legacyCacheDir := realTempDir(t)
	legacyPayload, _ := json.Marshal(map[string]any{
		"version": diskCacheSchemaVersion,
		"last_snapshot": map[string]any{
			"library": map[string]any{"people": []any{}, "unassigned": []any{}, "unlisted": []any{}, "version": "old"},
		},
	})
	writeFile(t, filepath.Join(legacyCacheDir, DiskCacheFilename), legacyPayload)
	legacyOpts := baseOpts
	legacyOpts.CacheDir = legacyCacheDir
	svcLegacy := NewService(legacyOpts)
	defer func() { _ = svcLegacy.Close() }()
	if _, isStale, err := svcLegacy.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false when warm record lacks scope fingerprint, got err=%v stale=%v", err, isStale)
	}
}

func TestDiskCacheDirtyRetainedOnFlushFailure(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("POSIX directory chmod 0500 test requires non-root Unix")
	}
	root := realTempDir(t)
	cacheDir := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))

	svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: cacheDir})
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if err := os.Chmod(cacheDir, 0o500); err != nil {
		t.Fatalf("chmod 0500: %v", err)
	}
	defer func() { _ = os.Chmod(cacheDir, 0o700) }()

	if err := svc.flushDiskCacheSync(); err == nil {
		t.Fatal("expected flush error on read-only cacheDir")
	}
	if !svc.cache.isDirty() {
		t.Fatal("dirty flag MUST remain true after failed atomic write")
	}

	if err := os.Chmod(cacheDir, 0o700); err != nil {
		t.Fatalf("chmod 0700: %v", err)
	}
	if err := svc.Close(); err != nil {
		t.Fatalf("Close after restoring permissions: %v", err)
	}
	if svc.cache.isDirty() {
		t.Fatal("expected dirty=false after successful flush")
	}
	if _, err := os.Stat(filepath.Join(cacheDir, DiskCacheFilename)); err != nil {
		t.Fatalf("expected cache file written after retry: %v", err)
	}
}

func TestDiskCacheDurableInvalidationErrorOnReadOnlyDirWithWarmFile(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("POSIX directory chmod 0500 test requires non-root Unix")
	}
	root := realTempDir(t)
	stateDir := realTempDir(t)
	cacheDir := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))
	regPath := filepath.Join(stateDir, "library.json")

	opts := Options{
		AllowedRoots: []string{root},
		RegistryPath: regPath,
		CacheDir:     cacheDir,
	}

	// 1. Warm the SSD cache so library-scan-cache.v1.json exists on disk with a warm snapshot.
	svc1 := NewService(opts)
	snap, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// 2. Make cacheDir read-only (0500) so neither atomic rewrite nor fallback unlink can succeed.
	if err := os.Chmod(cacheDir, 0o500); err != nil {
		t.Fatalf("chmod 0500: %v", err)
	}
	defer func() { _ = os.Chmod(cacheDir, 0o700) }()

	// 3. Invalidation reports the error; an import cannot start without a fresh guard.
	//    and retain dirty=true while the stale warm file remains on disk.
	svc2 := NewService(opts)
	defer func() {
		_ = os.Chmod(cacheDir, 0o700)
		_ = svc2.Close()
	}()
	if err := svc2.invalidateCacheDurable(); err == nil {
		t.Fatal("expected error from invalidateCacheDurable when read-only cacheDir retains existing warm file")
	}
	if !svc2.cache.isDirty() {
		t.Fatal("expected dirty=true after failed durable invalidation")
	}
	callbackRan := false
	if receipt, err := svc2.RunExternalMutation(context.Background(), snap.Version, SnapshotOptions{IncludeUnlisted: true}, func(_ ExternalMutationContext) error {
		callbackRan = true
		return nil
	}); err == nil || receipt != nil || callbackRan {
		t.Fatalf("import started without a fresh guard: %+v, %v, callback=%t", receipt, err, callbackRan)
	}

	// 4. Restore 0700 -> durable invalidation now succeeds and clears persisted last_snapshot cleanly.
	if err := os.Chmod(cacheDir, 0o700); err != nil {
		t.Fatalf("chmod 0700: %v", err)
	}
	if err := svc2.invalidateCacheDurable(); err != nil {
		t.Fatalf("invalidateCacheDurable after restoring permissions: %v", err)
	}
	svc3 := NewService(opts)
	defer func() { _ = svc3.Close() }()
	if _, isStale, err := svc3.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true); err != nil || isStale {
		t.Fatalf("expected stale=false after successful durable invalidation, got err=%v stale=%v", err, isStale)
	}
}

func TestParallelSiblingWalkBudgetDeterministic(t *testing.T) {
	root := realTempDir(t)
	bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
	// 10 sibling person folders × 10 BAM files = 100 files; MaxFiles = 75 triggers the
	// parallel sibling walk (remFiles >= 64) AND crosses MaxFiles mid-batch!
	for p := 0; p < 10; p++ {
		pdir := filepath.Join(root, fmt.Sprintf("Person_%02d", p))
		for f := 0; f < 10; f++ {
			writeFile(t, filepath.Join(pdir, fmt.Sprintf("f_%02d.bam", f)), bam)
		}
	}

	serialSvc := NewService(Options{
		AllowedRoots: []string{root},
		MaxFiles:     75,
		Workers:      1,
	})
	serialLib, err := serialSvc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("serial Snapshot: %v", err)
	}
	if !serialLib.Truncated {
		t.Fatal("expected serialLib.Truncated=true at MaxFiles=75")
	}

	for run := 0; run < 5; run++ {
		parSvc := NewService(Options{
			AllowedRoots: []string{root},
			MaxFiles:     75,
			Workers:      8,
		})
		parLib, err := parSvc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("parallel run %d Snapshot: %v", run, err)
		}
		if parLib.Truncated != serialLib.Truncated || parLib.Version != serialLib.Version || len(parLib.People) != len(serialLib.People) {
			t.Fatalf("run %d: parallel walk diverged from serial: par=(truncated=%v people=%d version=%s) serial=(truncated=%v people=%d version=%s)",
				run, parLib.Truncated, len(parLib.People), parLib.Version, serialLib.Truncated, len(serialLib.People), serialLib.Version)
		}
		for i := range serialLib.People {
			if parLib.People[i].Name != serialLib.People[i].Name || len(parLib.People[i].Files) != len(serialLib.People[i].Files) {
				t.Fatalf("run %d person %d mismatch: par=%+v serial=%+v", run, i, parLib.People[i], serialLib.People[i])
			}
		}
	}
}

func TestDiskCacheDurableMutationInvalidationBeforeRestart(t *testing.T) {
	root := realTempDir(t)
	stateDir := realTempDir(t)
	cacheDir := realTempDir(t)

	aliceDir := filepath.Join(root, "Alice")
	writeFile(t, filepath.Join(aliceDir, "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))
	regPath := filepath.Join(stateDir, "library.json")

	opts := Options{
		AllowedRoots: []string{root},
		RegistryPath: regPath,
		CacheDir:     cacheDir,
	}

	// 1. Warm SSD cache and flush it to disk via Close().
	svc1 := NewService(opts)
	snap1, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(snap1.People) != 1 {
		t.Fatalf("svc1 Snapshot: err=%v people=%d", err, len(snap1.People))
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// 2. Reopen svc2, run a real mutation (EditPerson renaming Alice -> Alicia), then DO NOT call Close()
	//    (simulating immediate process exit / crash right after mutation completes!).
	svc2 := NewService(opts)
	// Stop its timer only after the restart assertions, before later policy-hook tests.
	defer svc2.Close()
	before, err := svc2.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(before.People) != 1 {
		t.Fatalf("svc2 Snapshot: err=%v", err)
	}
	personID := before.People[0].ID
	if _, err := svc2.EditPerson(context.Background(), personID, EditPersonRequest{
		Version: before.Version,
		Name:    "Alicia Renamed",
		Note:    "Updated",
		HasNote: true,
	}); err != nil {
		t.Fatalf("EditPerson: %v", err)
	}
	// Intentionally skip svc2.Close() to simulate immediate crash after mutation.

	// 3. Restart svc3: persisted last_snapshot MUST have been durably cleared on mutation!
	svc3 := NewService(opts)
	defer func() { _ = svc3.Close() }()
	after, isStale, err := svc3.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true)
	if err != nil {
		t.Fatalf("svc3 SnapshotWithStale: %v", err)
	}
	if isStale {
		t.Fatal("expected stale=false on restart after durable mutation invalidation")
	}
	if len(after.People) != 1 || after.People[0].Name != "Alicia Renamed" {
		t.Fatalf("expected post-mutation name Alicia Renamed, got %+v", after.People)
	}
}

func TestRemoteNeverServesStaleAndCloseAdmissionRace(t *testing.T) {
	root := realTempDir(t)
	cacheDir := realTempDir(t)
	writeFile(t, filepath.Join(root, "Alice", "alice.bam"), buildTestBAM(t, "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n"))

	opts := Options{AllowedRoots: []string{root}, CacheDir: cacheDir}
	svc1 := NewService(opts)
	if _, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// Remote requests must NEVER receive stale=true even with a warm SSD cache.
	svc2 := NewService(opts)
	snap, isStale, err := svc2.SnapshotWithStale(context.Background(), SnapshotOptions{RedactRemote: true}, true)
	if err != nil {
		t.Fatalf("remote SnapshotWithStale: %v", err)
	}
	if isStale {
		t.Fatal("remote request must never receive stale=true")
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person, got %d", len(snap.People))
	}
	_ = svc2.Close()

	// Shutdown-during-admission stress test: concurrent SnapshotWithStale + Close must not race bgWG.
	for iter := 0; iter < 10; iter++ {
		s := NewService(opts)
		var wg sync.WaitGroup
		for g := 0; g < 6; g++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				_, _, _ = s.SnapshotWithStale(context.Background(), SnapshotOptions{IncludeUnlisted: true}, true)
			}()
		}
		_ = s.Close()
		wg.Wait()
	}
}

// Version 1 cache files predate the racily-clean content checks (#2787), so their header
// and fingerprint entries may describe a file that changed within its timestamp granularity.
func TestDiskCacheDiscardsVersion1EntriesWrittenBeforeRacilyCleanChecks(t *testing.T) {
	writePayload := func(t *testing.T, version int) string {
		t.Helper()
		cacheDir := realTempDir(t)
		stamp := FileStamp{Dev: 1, Ino: 2, Size: 3, MtimeNs: 4, CtimeNs: 4}
		raw, err := json.Marshal(diskScanCachePayload{
			Version:      version,
			Headers:      []diskHeaderEntry{{Path: "/genomes/alice.bam", Stamp: stamp}},
			Fingerprints: []diskFPEntry{{Path: "/genomes/alice.bam", Stamp: stamp, Fingerprint: "wgse-fp1:racily-clean"}},
		})
		if err != nil {
			t.Fatalf("marshal payload: %v", err)
		}
		writeFile(t, filepath.Join(cacheDir, DiskCacheFilename), raw)
		return cacheDir
	}
	loadedEntries := func(t *testing.T, cacheDir string) (int, int) {
		t.Helper()
		svc := NewService(Options{AllowedRoots: []string{realTempDir(t)}, CacheDir: cacheDir})
		defer func() { _ = svc.Close() }()
		svc.cache.mu.Lock()
		defer svc.cache.mu.Unlock()
		return len(svc.cache.headers), len(svc.cache.fingerprints)
	}

	if headers, fps := loadedEntries(t, writePayload(t, diskCacheSchemaVersion)); headers != 1 || fps != 1 {
		t.Fatalf("current-version cache should load, got headers=%d fingerprints=%d", headers, fps)
	}
	for _, oldVersion := range []int{1, 2} {
		if headers, fps := loadedEntries(t, writePayload(t, oldVersion)); headers != 0 || fps != 0 {
			t.Fatalf("version %d cache entries must be discarded, got headers=%d fingerprints=%d", oldVersion, headers, fps)
		}
	}
}
