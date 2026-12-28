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

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestResolveFileLocationRechecksRegistryAlias(t *testing.T) {
	ctx := context.Background()
	root := realTempDir(t)
	scan := filepath.Join(root, "library")
	folder := filepath.Join(scan, "Alice")
	file := filepath.Join(folder, "sample.bam")
	writeFile(t, file, buildTestBAM(t, "@HD\tVN:1.6\n"))
	writeFile(t, filepath.Join(folder, GenomeConfigFileName), []byte("[entry]\nname = 'Alice'\nexcluded = ['sample.bam']\n"))
	alias := filepath.Join(root, "links", "alias.bam")
	if err := os.Mkdir(filepath.Dir(alias), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(file, alias); err != nil {
		t.Skipf("symlink unavailable: %v", err)
	}
	id := PathID(file)
	registry := filepath.Join(root, "library.json")
	data, err := json.Marshal(RegistryFile{
		Revision: "r1",
		Assignments: map[string]RegistryAssignment{
			id: {Person: "bob", Name: "Bob", Root: PathID(root), Path: "links/alias.bam"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, registry, data)
	svc := NewService(Options{AllowedRoots: []string{scan}, BrowseRoots: []string{root}, RegistryPath: registry})
	defer svc.Close()
	useSettledObservationClock(svc)
	opts := SnapshotOptions{RedactRemote: true}
	got, err := svc.ResolveFileLocation(ctx, id, opts)
	if !confined.SupportsDirFDLinks() {
		if err != nil || got != nil {
			t.Fatalf("unsupported alias exposed excluded file: %+v, err=%v", got, err)
		}
		return
	}
	if err != nil || got == nil || got.Location != file {
		t.Fatalf("expected assignment through alias, got %+v, err=%v", got, err)
	}
	if err := os.Remove(alias); err != nil {
		t.Fatal(err)
	}
	if got, err := svc.ResolveFileLocation(ctx, id, opts); err != nil || got != nil {
		t.Fatalf("excluded file still visible after removing registry alias: %+v, err=%v", got, err)
	}
}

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
	useSettledObservationClock(svc)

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

// Regression test for Astra Finding 1 (P0): a sibling folder's genome.toml can hide
// a file in another folder via a cross-folder [[files]] reference, so the ResolveFileLocation
// fast path MUST validate all published catalogs and immediately observe visibility changes.
func TestResolveFileLocationSiblingCatalogCrossFolderHideInvalidatesFastPath(t *testing.T) {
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

	bobCatalog := filepath.Join(bobDir, GenomeConfigFileName)
	initialBobTOML := "name = \"Bob\"\n"
	if err := os.WriteFile(bobCatalog, []byte(initialBobTOML), 0o600); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: filepath.Join(stateDir, "library.json"),
	})
	useSettledObservationClock(svc)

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
		t.Fatalf("alice.vcf not found in initial snapshot: %+v", snap.People)
	}

	// Confirm fast-path hit before sibling catalog changes.
	hitsBefore := svc.Stats().FileResolveHits
	rf, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
	if err != nil || rf == nil || rf.Location != aliceFile {
		t.Fatalf("expected fast-path resolution of alice.vcf, got rf=%+v err=%v", rf, err)
	}
	if svc.Stats().FileResolveHits != hitsBefore+1 {
		t.Fatalf("expected FileResolveHits=%d, got %d", hitsBefore+1, svc.Stats().FileResolveHits)
	}

	// Case A: Edit existing sibling catalog in place to hide ../Alice/alice.vcf via cross-folder reference.
	hideAliceTOML := "name = \"Bob\"\n\n[[files]]\npath = \"../Alice/alice.vcf\"\nrole = \"vcf\"\nhidden = true\n"
	if err := os.WriteFile(bobCatalog, []byte(hideAliceTOML), 0o600); err != nil {
		t.Fatal(err)
	}
	rfAfterEdit, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("ResolveFileLocation after sibling catalog edit: %v", err)
	}
	if rfAfterEdit != nil {
		t.Fatalf("expected alice.vcf to be hidden after sibling catalog cross-folder hide, got %+v", rfAfterEdit)
	}

	// Case B: Remove sibling catalog, re-snapshot (Bob has HasCatalog=false, alice.vcf visible again),
	// then create a brand-new sibling catalog hiding ../Alice/alice.vcf.
	if err := os.Remove(bobCatalog); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("re-Snapshot without Bob catalog: %v", err)
	}
	rfVisible, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
	if err != nil || rfVisible == nil {
		t.Fatalf("expected alice.vcf visible again after removing sibling catalog, got rf=%+v err=%v", rfVisible, err)
	}

	if err := os.WriteFile(bobCatalog, []byte(hideAliceTOML), 0o600); err != nil {
		t.Fatal(err)
	}
	rfAfterNewCatalog, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("ResolveFileLocation after creating sibling catalog: %v", err)
	}
	if rfAfterNewCatalog != nil {
		t.Fatalf("expected alice.vcf to be hidden after newly created sibling catalog, got %+v", rfAfterNewCatalog)
	}
}

// Regression test for Astra Finding 2 (P0): cached file resolution MUST NOT mix an older
// published snapshot with mutable live scanCache.dirs updated mid-scan, and MUST reject
// fast-path hits when a concurrent snapshot publication advances publishGen.
func TestResolveFileLocationDoesNotMixSnapshotGenerationsDuringConcurrentScan(t *testing.T) {
	t.Run("InProgressScanMutatingDirCache", func(t *testing.T) {
		tmp := realTempDir(t)
		libRoot := filepath.Join(tmp, "library")
		stateDir := filepath.Join(tmp, "state")
		aliceDir := filepath.Join(libRoot, "Alice")
		bobDir := filepath.Join(libRoot, "Bob")
		zedDir := filepath.Join(libRoot, "Zed")
		for _, d := range []string{aliceDir, bobDir, zedDir, stateDir} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}

		vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
		aliceFile := filepath.Join(aliceDir, "alice.vcf")
		zedFile := filepath.Join(zedDir, "zed.vcf")
		bobCatalog := filepath.Join(bobDir, GenomeConfigFileName)
		if err := os.WriteFile(aliceFile, vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(zedFile, vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(bobCatalog, []byte("name = \"Bob\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		var hookMu sync.Mutex
		pauseOnZed := false
		pausedInScan := make(chan struct{})
		releaseScan := make(chan struct{})
		release := sync.OnceFunc(func() { close(releaseScan) })
		t.Cleanup(release)
		var pauseOnce sync.Once

		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: filepath.Join(stateDir, "library.json"),
			Workers:      1, // deterministic alphabetical walk: Alice -> Bob -> Zed
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				hookMu.Lock()
				shouldPause := pauseOnZed && filepath.Clean(p) == filepath.Clean(zedFile)
				hookMu.Unlock()
				if shouldPause {
					pauseOnce.Do(func() { close(pausedInScan) })
					<-releaseScan
				}
				return false, nil
			},
		})
		useSettledObservationClock(svc)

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
			t.Fatalf("alice.vcf not found in initial snapshot")
		}

		// Update Bob's catalog to hide ../Alice/alice.vcf, and also touch zed.vcf so
		// scanAndBuild inspects zed.vcf AFTER Bob's new catalog stamp is written to s.cache.dirs.
		hideAliceTOML := "name = \"Bob\"\n\n[[files]]\npath = \"../Alice/alice.vcf\"\nrole = \"vcf\"\nhidden = true\n"
		if err := os.WriteFile(bobCatalog, []byte(hideAliceTOML), 0o600); err != nil {
			t.Fatal(err)
		}
		updatedZed := append(append([]byte(nil), vcfHeader...), []byte("chr1\t10\t.\tA\tG\t50\tPASS\t.\n")...)
		if err := os.WriteFile(zedFile, updatedZed, 0o600); err != nil {
			t.Fatal(err)
		}

		hookMu.Lock()
		pauseOnZed = true
		hookMu.Unlock()

		scanDone := make(chan error, 1)
		go func() {
			_, serr := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			scanDone <- serr
		}()

		select {
		case <-pausedInScan:
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for concurrent Snapshot to pause mid-scan on zed.vcf")
		}

		// Confirm we are in the exact mixed-generation window: live s.cache.dirs[bobDir]
		// already has the new catalog stamp while s.cache.published still holds pub1!
		svc.cache.mu.Lock()
		liveBob := svc.cache.dirs[bobDir]
		pubBob := svc.cache.published.dirs[bobDir]
		svc.cache.mu.Unlock()
		if liveBob == nil || liveBob.CatalogStamp == pubBob.CatalogStamp {
			release()
			<-scanDone
			t.Fatalf("test setup failed to reach mixed-generation window: liveBob=%+v pubBob=%+v", liveBob, pubBob)
		}

		hitsBefore := svc.Stats().FileResolveHits
		resolveCh := make(chan struct {
			rf  *ResolvedFile
			err error
		}, 1)
		go func() {
			rf, rerr := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
			resolveCh <- struct {
				rf  *ResolvedFile
				err error
			}{rf, rerr}
		}()

		// While scanAndBuild is still paused, ResolveFileLocation MUST NOT return stale
		// alice.vcf from pub1; it must reject the fast path and wait for scanMu.
		select {
		case got := <-resolveCh:
			release()
			<-scanDone
			t.Fatalf("ResolveFileLocation returned early with mixed snapshot/dir state: rf=%+v err=%v", got.rf, got.err)
		case <-time.After(50 * time.Millisecond):
		}

		release()
		if serr := <-scanDone; serr != nil {
			t.Fatalf("concurrent Snapshot failed: %v", serr)
		}

		select {
		case got := <-resolveCh:
			if got.err != nil {
				t.Fatalf("ResolveFileLocation failed: %v", got.err)
			}
			if got.rf != nil {
				t.Fatalf("expected nil (hidden) after concurrent scan published, got %+v", got.rf)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for ResolveFileLocation after releasing scan")
		}
		if svc.Stats().FileResolveHits != hitsBefore {
			t.Fatalf("stale fast path must not record a hit: before=%d after=%d", hitsBefore, svc.Stats().FileResolveHits)
		}
	})

	t.Run("ConcurrentPublishAdvancesPublishGen", func(t *testing.T) {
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

		var hookMu sync.Mutex
		pauseAliceOnce := false
		inFastPath := make(chan struct{})
		releaseFastPath := make(chan struct{})
		release := sync.OnceFunc(func() { close(releaseFastPath) })
		t.Cleanup(release)
		var once sync.Once

		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: filepath.Join(stateDir, "library.json"),
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				hookMu.Lock()
				shouldPause := pauseAliceOnce && filepath.Clean(p) == filepath.Clean(aliceFile)
				if shouldPause {
					pauseAliceOnce = false
				}
				hookMu.Unlock()
				if shouldPause {
					once.Do(func() { close(inFastPath) })
					<-releaseFastPath
				}
				return false, nil
			},
		})
		useSettledObservationClock(svc)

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
			t.Fatalf("alice.vcf not found in initial snapshot")
		}

		svc.cache.mu.Lock()
		pubGenBefore := svc.cache.publishGen
		invGenBefore := svc.cache.invalidationGen
		svc.cache.mu.Unlock()

		hookMu.Lock()
		pauseAliceOnce = true
		hookMu.Unlock()

		hitsBefore := svc.Stats().FileResolveHits
		resolveCh := make(chan struct {
			rf  *ResolvedFile
			err error
		}, 1)
		go func() {
			rf, rerr := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{IncludeUnlisted: true})
			resolveCh <- struct {
				rf  *ResolvedFile
				err error
			}{rf, rerr}
		}()

		select {
		case <-inFastPath:
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for ResolveFileLocation fast path to pause on alice.vcf")
		}

		// Modify unrelated bob.vcf and publish a replacement snapshot WITHOUT calling Invalidate().
		updatedBob := append(append([]byte(nil), vcfHeader...), []byte("chr1\t20\t.\tC\tT\t50\tPASS\t.\n")...)
		if err := os.WriteFile(bobFile, updatedBob, 0o600); err != nil {
			release()
			t.Fatal(err)
		}
		if _, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
			release()
			t.Fatalf("replacement Snapshot: %v", err)
		}

		svc.cache.mu.Lock()
		pubGenAfter := svc.cache.publishGen
		invGenAfter := svc.cache.invalidationGen
		svc.cache.mu.Unlock()
		if pubGenAfter <= pubGenBefore {
			release()
			t.Fatalf("expected publishGen to advance on snapshot publish: before=%d after=%d", pubGenBefore, pubGenAfter)
		}
		if invGenAfter != invGenBefore {
			release()
			t.Fatalf("unexpected invalidationGen change on publish: before=%d after=%d", invGenBefore, invGenAfter)
		}

		release()
		select {
		case got := <-resolveCh:
			if got.err != nil {
				t.Fatalf("ResolveFileLocation failed: %v", got.err)
			}
			if got.rf == nil || got.rf.Location != aliceFile {
				t.Fatalf("expected fallback resolution of alice.vcf, got %+v", got.rf)
			}
		case <-time.After(5 * time.Second):
			t.Fatal("timed out waiting for ResolveFileLocation after concurrent publish")
		}

		if svc.Stats().FileResolveHits != hitsBefore {
			t.Fatalf("fast path must reject stale generation when publishGen advances: before=%d after=%d", hitsBefore, svc.Stats().FileResolveHits)
		}
	})

	t.Run("CancelledScanDoesNotReviveStaleVisibility", func(t *testing.T) {
		tmp := realTempDir(t)
		libRoot := filepath.Join(tmp, "library")
		stateDir := filepath.Join(tmp, "state")
		aliceDir := filepath.Join(libRoot, "Alice")
		bobDir := filepath.Join(libRoot, "Bob")
		zedDir := filepath.Join(libRoot, "Zed")
		for _, d := range []string{aliceDir, bobDir, zedDir, stateDir} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}

		vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
		aliceFile := filepath.Join(aliceDir, "alice.vcf")
		zedFile := filepath.Join(zedDir, "zed.vcf")
		bobCatalog := filepath.Join(bobDir, GenomeConfigFileName)
		if err := os.WriteFile(aliceFile, vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(zedFile, vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(bobCatalog, []byte("name = \"Bob\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		var hookMu sync.Mutex
		pauseOnZed := false
		pausedInScan := make(chan struct{})
		releaseScan := make(chan struct{})
		release := sync.OnceFunc(func() { close(releaseScan) })
		t.Cleanup(release)
		var pauseOnce sync.Once

		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: filepath.Join(stateDir, "library.json"),
			Workers:      1, // deterministic alphabetical walk: Alice -> Bob -> Zed
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				hookMu.Lock()
				shouldPause := pauseOnZed && filepath.Clean(p) == filepath.Clean(zedFile)
				hookMu.Unlock()
				if shouldPause {
					pauseOnce.Do(func() { close(pausedInScan) })
					<-releaseScan
				}
				return false, nil
			},
		})
		useSettledObservationClock(svc)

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
			t.Fatalf("alice.vcf not found in initial snapshot")
		}

		svc.cache.mu.Lock()
		stalePub := svc.cache.published
		svc.cache.mu.Unlock()
		if stalePub == nil {
			t.Fatal("expected published snapshot after initial scan")
		}

		// Update Bob's catalog to hide ../Alice/alice.vcf and modify zed.vcf so the scan
		// updates s.cache.dirs[bobDir] with Bob's new catalog stamp before pausing on Zed.
		hideAliceTOML := "name = \"Bob\"\n\n[[files]]\npath = \"../Alice/alice.vcf\"\nrole = \"vcf\"\nhidden = true\n"
		if err := os.WriteFile(bobCatalog, []byte(hideAliceTOML), 0o600); err != nil {
			t.Fatal(err)
		}
		updatedZed := append(append([]byte(nil), vcfHeader...), []byte("chr1\t10\t.\tA\tG\t50\tPASS\t.\n")...)
		if err := os.WriteFile(zedFile, updatedZed, 0o600); err != nil {
			t.Fatal(err)
		}

		hookMu.Lock()
		pauseOnZed = true
		hookMu.Unlock()

		scanCtx, cancelScan := context.WithCancel(context.Background())
		scanDone := make(chan error, 1)
		go func() {
			_, serr := svc.Snapshot(scanCtx, SnapshotOptions{IncludeUnlisted: true})
			scanDone <- serr
		}()

		select {
		case <-pausedInScan:
		case <-time.After(5 * time.Second):
			cancelScan()
			release()
			t.Fatal("timed out waiting for cancellable Snapshot to pause on zed.vcf")
		}

		// Confirm s.cache.dirs[bobDir] already holds Bob's new catalog stamp while stalePub
		// still holds the pre-hide catalog stamp.
		svc.cache.mu.Lock()
		liveBob := svc.cache.dirs[bobDir]
		pubBob := stalePub.dirs[bobDir]
		svc.cache.mu.Unlock()
		if liveBob == nil || liveBob.CatalogStamp == pubBob.CatalogStamp {
			cancelScan()
			release()
			<-scanDone
			t.Fatalf("expected live dir cache to hold Bob's updated catalog stamp: liveBob=%+v pubBob=%+v", liveBob, pubBob)
		}

		// Even before cancellation clears snapshots, validateCachedTree MUST validate against
		// stalePub.dirs (immutable), NOT live s.cache.dirs, so stalePub cannot validate as fresh.
		if svc.validateCachedTree(context.Background(), stalePub, []string{libRoot}, 1, false, func(context.Context, string) (bool, error) {
			return false, nil
		}) {
			cancelScan()
			release()
			<-scanDone
			t.Fatal("validateCachedTree validated stale published snapshot against mutated live s.cache.dirs")
		}

		// Cancel the in-flight scan before it can publish a replacement snapshot.
		cancelScan()
		hookMu.Lock()
		pauseOnZed = false
		hookMu.Unlock()
		release()

		if serr := <-scanDone; serr == nil {
			t.Fatal("expected cancelled Snapshot to return error")
		}

		// Cancelled scan that mutated s.cache.dirs MUST have cleared lastSnapshot & published.
		svc.cache.mu.Lock()
		remSnap := svc.cache.lastSnapshot
		remPub := svc.cache.published
		svc.cache.mu.Unlock()
		if remSnap != nil || remPub != nil {
			t.Fatalf("cancelled scan left stale snapshot reusable: lastSnapshot=%v published=%v", remSnap != nil, remPub != nil)
		}

		// Subsequent ResolveFileLocation (locked fallback) MUST NOT revive Alice's newly-hidden file.
		rf, err := svc.ResolveFileLocation(context.Background(), aliceID, SnapshotOptions{RedactRemote: true})
		if err != nil {
			t.Fatalf("ResolveFileLocation after cancelled scan: %v", err)
		}
		if rf != nil {
			t.Fatalf("cancelled scan revived stale visibility for alice.vcf: got %+v", rf)
		}

		// Subsequent full Snapshot MUST also withhold Alice's newly-hidden file.
		afterSnap, err := svc.Snapshot(context.Background(), SnapshotOptions{RedactRemote: true})
		if err != nil {
			t.Fatalf("Snapshot after cancelled scan: %v", err)
		}
		for _, p := range afterSnap.People {
			for _, f := range p.Files {
				if f.ID == aliceID {
					t.Fatalf("Snapshot after cancelled scan revived hidden alice.vcf: %+v", f)
				}
			}
		}
	})
}
