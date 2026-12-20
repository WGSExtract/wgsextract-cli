package library

import (
	"bytes"
	"context"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// TestInterleavingConcurrentCatalogRegistryAndWorkspaceSavesRejectStaleStamp verifies
// optimistic-concurrency protection across all three confined library writers: when two
// goroutines load the same FileStamp/Revision and race from a channel barrier to save
// conflicting updates, strictly one succeeds and the second fails with 409 library_changed.
func TestInterleavingConcurrentCatalogRegistryAndWorkspaceSavesRejectStaleStamp(t *testing.T) {
	noOnline := func(context.Context, string) (bool, error) { return false, nil }

	t.Run("genome-config.toml", func(t *testing.T) {
		folder := realTempDir(t)
		initial := &MyGenomesEntry{
			Folder:           folder,
			Name:             "Initial",
			Kind:             "genome",
			PrimaryBySlot:    map[string]string{},
			PrimaryByPathKey: map[string]string{},
			OriginByPathKey:  map[string]Origin{},
			ExcludedPathKeys: map[string]struct{}{},
			Raw:              map[string]any{},
		}
		if err := WriteGenomeConfigConfined(context.Background(), initial, noOnline); err != nil {
			t.Fatalf("initial WriteGenomeConfigConfined: %v", err)
		}
		stamp := *initial.ConfigStamp

		makeCandidate := func(name string) *MyGenomesEntry {
			st := stamp
			return &MyGenomesEntry{
				Folder:           folder,
				Name:             name,
				Kind:             "genome",
				ConfigStamp:      &st,
				PrimaryBySlot:    map[string]string{},
				PrimaryByPathKey: map[string]string{},
				OriginByPathKey:  map[string]Origin{},
				ExcludedPathKeys: map[string]struct{}{},
				Raw:              map[string]any{},
			}
		}

		cands := []*MyGenomesEntry{makeCandidate("Alice-Writer"), makeCandidate("Bob-Writer")}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				<-start
				errs[idx] = WriteGenomeConfigConfined(context.Background(), cands[idx], noOnline)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		dirFD, derr := confined.OpenDirNoFollow(folder)
		if derr != nil {
			t.Fatal(derr)
		}
		defer dirFD.Close()
		reloaded, _ := ReadGenomeConfigConfined(context.Background(), dirFD, folder, noOnline)
		if reloaded.Unreadable || reloaded.Entry == nil {
			t.Fatalf("reloaded genome-config unreadable: %+v", reloaded)
		}
		if reloaded.Entry.Name != cands[winnerIdx].Name {
			t.Fatalf("on-disk name %q does not match winner %q", reloaded.Entry.Name, cands[winnerIdx].Name)
		}
	})

	t.Run("library.json", func(t *testing.T) {
		regPath := filepath.Join(realTempDir(t), "library.json")
		initReg := &RegistryFile{
			Revision:    "rev-0",
			Assignments: map[string]RegistryAssignment{},
			People:      map[string]RegistryPerson{},
			Visibility:  map[string]RegistryVisEntry{},
		}
		initStamp, err := WriteRegistryFileConfined(context.Background(), regPath, initReg, nil, "", noOnline)
		if err != nil {
			t.Fatalf("initial WriteRegistryFileConfined: %v", err)
		}

		revs := []string{"rev-writer-a", "rev-writer-b"}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				st := *initStamp
				reg := &RegistryFile{
					Revision:    revs[idx],
					Assignments: map[string]RegistryAssignment{},
					People:      map[string]RegistryPerson{},
					Visibility:  map[string]RegistryVisEntry{},
				}
				<-start
				_, errs[idx] = WriteRegistryFileConfined(context.Background(), regPath, reg, &st, "rev-0", noOnline)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		reloaded := ReadRegistryFile(context.Background(), regPath, noOnline)
		if reloaded.Status != RegistryOK || reloaded.File == nil {
			t.Fatalf("reloaded registry unreadable: %+v", reloaded)
		}
		if reloaded.File.Revision != revs[winnerIdx] {
			t.Fatalf("on-disk revision %q does not match winner %q", reloaded.File.Revision, revs[winnerIdx])
		}
	})

	t.Run("wgsextract.sample.toml", func(t *testing.T) {
		folder := realTempDir(t)
		sampleFile := filepath.Join(folder, "sample.bam")
		if err := os.WriteFile(sampleFile, []byte("BAM\x01payload"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := WriteSampleWorkspaceOverrideConfined(context.Background(), folder, sampleFile, true, map[string]string{"sex": "Unknown"}, nil, noOnline); err != nil {
			t.Fatalf("initial WriteSampleWorkspaceOverrideConfined: %v", err)
		}
		wsPath := filepath.Join(folder, WorkspaceFileName)
		meta, err := statLocalPathNoFollow(wsPath)
		if err != nil {
			t.Fatal(err)
		}
		initStamp := stampFromMeta(meta)

		sexes := []string{"Male", "Female"}
		start := make(chan struct{})
		errs := make([]error, 2)
		var wg sync.WaitGroup
		for i := range 2 {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				st := initStamp
				<-start
				errs[idx] = WriteSampleWorkspaceOverrideConfined(
					context.Background(),
					folder,
					sampleFile,
					true,
					map[string]string{"sex": sexes[idx]},
					&st,
					noOnline,
				)
			}(i)
		}
		close(start)
		wg.Wait()

		winnerIdx := assertExactlyOneWonAndOneLibraryChanged(t, errs)
		dirFD, derr := confined.OpenDirNoFollow(folder)
		if derr != nil {
			t.Fatal(derr)
		}
		defer dirFD.Close()
		ws, _ := ReadSampleWorkspaceConfined(context.Background(), dirFD, folder, true, false, noOnline)
		if ws == nil || !ws.Valid {
			t.Fatalf("reloaded workspace invalid: %+v", ws)
		}
		if got := ws.FolderOverride["sex"]; got != sexes[winnerIdx] {
			t.Fatalf("on-disk workspace sex %q does not match winner %q", got, sexes[winnerIdx])
		}
	})
}

func assertExactlyOneWonAndOneLibraryChanged(t *testing.T, errs []error) int {
	t.Helper()
	winnerIdx := -1
	conflicts := 0
	for i, err := range errs {
		if err == nil {
			if winnerIdx >= 0 {
				t.Fatalf("both concurrent stale-stamp writers succeeded (lost update!)")
			}
			winnerIdx = i
			continue
		}
		apiErr, ok := AsAPIError(err)
		if !ok || apiErr.Status != http.StatusConflict || apiErr.Code != "library_changed" {
			t.Fatalf("writer %d expected 409 library_changed, got %v", i, err)
		}
		conflicts++
	}
	if winnerIdx < 0 || conflicts != 1 {
		t.Fatalf("expected 1 winner and 1 library_changed conflict, got winner=%d conflicts=%d errs=%v", winnerIdx, conflicts, errs)
	}
	return winnerIdx
}

// TestInterleavingSaveAndDeletePersonPhotoStrictlySerialized races JPEG upload, PNG
// upload, and photo deletion on the same person folder from a channel barrier, proving
// lockPersonPhotoFolder serializes all operations cleanly, releases its refcounted entry,
// and leaves at most one active person_photo.* file with no stale shadowed sibling.
func TestInterleavingSaveAndDeletePersonPhotoStrictlySerialized(t *testing.T) {
	tmp := realTempDir(t)
	root := filepath.Join(tmp, "genomes")
	personDir := filepath.Join(root, "Ada Lovelace")
	stateDir := filepath.Join(tmp, "state")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(personDir, "ada.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(stateDir, "library.json"),
		IsOnlineOnlyPath: func(context.Context, string) (bool, error) {
			return false, nil
		},
	})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person, got %d", len(snap.People))
	}
	personID := snap.People[0].ID

	// Minimal valid JPEG & PNG magic headers matching SniffImageType.
	jpegBytes := append([]byte{0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 'J', 'F', 'I', 'F', 0x00}, bytes.Repeat([]byte{0x01}, 32)...)
	pngBytes := append([]byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'}, bytes.Repeat([]byte{0x02}, 32)...)

	start := make(chan struct{})
	errs := make([]error, 3)
	var wg sync.WaitGroup

	wg.Add(3)
	go func() {
		defer wg.Done()
		<-start
		_, errs[0] = svc.UploadPersonPhoto(context.Background(), personID, jpegBytes)
	}()
	go func() {
		defer wg.Done()
		<-start
		_, errs[1] = svc.UploadPersonPhoto(context.Background(), personID, pngBytes)
	}()
	go func() {
		defer wg.Done()
		<-start
		_, _, errs[2] = svc.DeletePersonPhoto(context.Background(), personID)
	}()

	close(start)
	wg.Wait()

	for i, opErr := range errs {
		if opErr != nil {
			t.Fatalf("photo op %d failed: %v", i, opErr)
		}
	}

	// Refcounted folder lock map must have no leaked entry for personDir.
	folderPhotoLocksMu.Lock()
	_, leaked := folderPhotoLocks[PathKey(personDir)]
	folderPhotoLocksMu.Unlock()
	if leaked {
		t.Fatal("folderPhotoLocks leaked entry after concurrent photo ops completed")
	}

	// At most one person_photo.* file may remain (no stale superseded extension left behind).
	entries, err := os.ReadDir(personDir)
	if err != nil {
		t.Fatal(err)
	}
	photoCount := 0
	for _, de := range entries {
		if isUploadPhotoName(de.Name()) {
			photoCount++
		}
	}
	if photoCount > 1 {
		t.Fatalf("expected at most 1 person_photo.* file after serialized upload/delete race, found %d", photoCount)
	}
}

// TestInterleavingSnapshotAndResolveVsWorkspaceRootSwitch pauses Snapshot and
// ResolveFileLocation mid-scan inside IsOnlineOnlyPath while SetAllowedRoots switches
// to a different workspace root (or revokes roots), proving stale scan results are
// discarded without poisoning scanCache and the retried scan reflects only the new roots.
func TestInterleavingSnapshotAndResolveVsWorkspaceRootSwitch(t *testing.T) {
	tmp := realTempDir(t)
	rootA := filepath.Join(tmp, "ws-a")
	rootB := filepath.Join(tmp, "ws-b")
	stateDir := filepath.Join(tmp, "state")
	for _, d := range []string{filepath.Join(rootA, "Alice"), filepath.Join(rootB, "Bob"), stateDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	fileA := filepath.Join(rootA, "Alice", "alice.vcf")
	fileB := filepath.Join(rootB, "Bob", "bob.vcf")
	if err := os.WriteFile(fileA, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(fileB, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}

	inScanA := make(chan struct{})
	releaseScanA := make(chan struct{})
	var pauseEnabled atomic.Bool
	var pausedOnce sync.Once

	svc := NewService(Options{
		AllowedRoots: []string{rootA},
		RegistryPath: filepath.Join(stateDir, "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			if pauseEnabled.Load() && strings.Contains(p, "alice.vcf") {
				pausedOnce.Do(func() {
					close(inScanA)
					<-releaseScanA
				})
			}
			return false, nil
		},
	})
	useSettledObservationClock(svc)

	// Capture fileA's ID from an initial snapshot before enabling the mid-scan pause.
	initSnap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(initSnap.People) != 1 || len(initSnap.People[0].Files) != 1 {
		t.Fatalf("initial Snapshot: err=%v snap=%+v", err, initSnap)
	}
	fileAID := initSnap.People[0].Files[0].ID

	// Force cache miss on next Snapshot so it enters scanAndBuild and hits the pause on alice.vcf.
	svc.Invalidate()
	pauseEnabled.Store(true)

	type snapRes struct {
		lib *Library
		err error
	}
	snapDone := make(chan snapRes, 1)
	go func() {
		lib, serr := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
		snapDone <- snapRes{lib: lib, err: serr}
	}()

	<-inScanA
	// Switch workspace from rootA to rootB while Snapshot is mid-scan on rootA!
	svc.SetAllowedRoots([]string{rootB})
	close(releaseScanA)

	res := <-snapDone
	if res.err != nil {
		t.Fatalf("Snapshot during workspace switch failed: %v", res.err)
	}
	if len(res.lib.People) != 1 || res.lib.People[0].Name != "Bob" {
		t.Fatalf("stale rootA data leaked across workspace switch: got people=%+v", res.lib.People)
	}

	// Follow-up Snapshot must hit cache for rootB with zero rootA leakage.
	beforeHits := svc.cache.snapshotStats().SnapshotHits
	snap2, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil || len(snap2.People) != 1 || snap2.People[0].Name != "Bob" {
		t.Fatalf("cached Snapshot after switch mismatch: err=%v snap=%+v", err, snap2)
	}
	if afterHits := svc.cache.snapshotStats().SnapshotHits; afterHits <= beforeHits {
		t.Fatalf("expected Snapshot cache hit after workspace switch retry, hits=%d -> %d", beforeHits, afterHits)
	}

	// Now verify ResolveFileLocation mid-scan root revocation never resolves a revoked file.
	svc.SetAllowedRoots([]string{rootA})
	inResolve := make(chan struct{})
	releaseResolve := make(chan struct{})
	var resolveOnce sync.Once
	svc.cfgMu.Lock()
	svc.opts.IsOnlineOnlyPath = func(_ context.Context, p string) (bool, error) {
		if strings.Contains(p, "alice.vcf") {
			resolveOnce.Do(func() {
				close(inResolve)
				<-releaseResolve
			})
		}
		return false, nil
	}
	svc.cfgMu.Unlock()
	svc.Invalidate()

	type resOut struct {
		rf  *ResolvedFile
		err error
	}
	resolveDone := make(chan resOut, 1)
	go func() {
		rf, rerr := svc.ResolveFileLocation(context.Background(), fileAID, SnapshotOptions{IncludeUnlisted: true})
		resolveDone <- resOut{rf: rf, err: rerr}
	}()

	<-inResolve
	svc.SetAllowedRoots(nil)
	close(releaseResolve)

	ro := <-resolveDone
	if ro.err != nil {
		t.Fatalf("ResolveFileLocation during root revocation failed: %v", ro.err)
	}
	if ro.rf != nil {
		t.Fatalf("revoked root file must not resolve after SetAllowedRoots(nil), got %+v", ro.rf)
	}
}

// TestInterleavingPolicyChangeSerializedWithInFlightMutation pauses EditPerson while it
// holds policyMu.RLock() and independently proves SetAllowDestructive and SetAllowedRoots
// both block on policyMu.Lock() until the in-flight mutation finishes, and hold the write
// lock (TryRLock() == false) when publishing policy updates.
func TestInterleavingPolicyChangeSerializedWithInFlightMutation(t *testing.T) {
	for _, tc := range []struct {
		name      string
		wantOp    string
		call      func(svc *Service)
		checkPost func(t *testing.T, svc *Service)
	}{
		{
			name:   "SetAllowDestructive",
			wantOp: "destructive",
			call:   func(svc *Service) { svc.SetAllowDestructive(false) },
			checkPost: func(t *testing.T, svc *Service) {
				if svc.AllowDestructive() {
					t.Fatal("expected AllowDestructive=false after serialized policy update")
				}
			},
		},
		{
			name:   "SetAllowedRoots",
			wantOp: "roots",
			call:   func(svc *Service) { svc.SetAllowedRoots(nil) },
			checkPost: func(t *testing.T, svc *Service) {
				if len(svc.AllowedRoots()) != 0 {
					t.Fatalf("expected empty AllowedRoots after serialized policy update, got %v", svc.AllowedRoots())
				}
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tmp := realTempDir(t)
			root := filepath.Join(tmp, "genomes")
			personDir := filepath.Join(root, "Grace Hopper")
			stateDir := filepath.Join(tmp, "state")
			for _, d := range []string{personDir, stateDir} {
				if err := os.MkdirAll(d, 0o755); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.WriteFile(filepath.Join(personDir, "grace.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o600); err != nil {
				t.Fatal(err)
			}

			var armed atomic.Bool
			inMutation := make(chan struct{})
			releaseMutation := make(chan struct{})
			var pauseOnce sync.Once

			svc := NewService(Options{
				AllowedRoots:     []string{root},
				RegistryPath:     filepath.Join(stateDir, "library.json"),
				AllowDestructive: true,
				IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
					if armed.Load() && strings.Contains(p, "grace.vcf") {
						pauseOnce.Do(func() {
							close(inMutation)
							<-releaseMutation
						})
					}
					return false, nil
				},
			})

			snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil || len(snap.People) != 1 {
				t.Fatalf("initial Snapshot: err=%v people=%d", err, len(snap.People))
			}
			personID := snap.People[0].ID

			var (
				mutationReleased atomic.Bool
				prematureLock    atomic.Bool
				writeLockNotHeld atomic.Bool
			)
			beforeLock := make(chan string, 1)
			acquiredLock := make(chan string, 1)
			svc.onBeforePolicyLock = func(op string) {
				beforeLock <- op
			}
			svc.onPolicyLockAcquired = func(op string) {
				// Zero-scheduling-dependence proof: the setter MUST genuinely hold policyMu.Lock()
				// (so TryRLock() MUST return false) AND cannot acquire before EditPerson releases RLock.
				if svc.policyMu.TryRLock() {
					svc.policyMu.RUnlock()
					writeLockNotHeld.Store(true)
				}
				if !mutationReleased.Load() {
					prematureLock.Store(true)
				}
				acquiredLock <- op
			}

			armed.Store(true)
			editDone := make(chan error, 1)
			go func() {
				_, eerr := svc.EditPerson(context.Background(), personID, EditPersonRequest{
					Version: snap.Version,
					Name:    "Admiral Grace",
				})
				editDone <- eerr
			}()

			<-inMutation
			// Verify EditPerson genuinely holds policyMu.RLock() (TryLock() MUST fail).
			if svc.policyMu.TryLock() {
				svc.policyMu.Unlock()
				close(releaseMutation)
				t.Fatal("EditPerson did not hold policyMu.RLock() during mutation")
			}

			setterDone := make(chan struct{})
			go func() {
				defer close(setterDone)
				tc.call(svc)
			}()

			if gotOp := <-beforeLock; gotOp != tc.wantOp {
				close(releaseMutation)
				t.Fatalf("unexpected pre-lock op %q, want %q", gotOp, tc.wantOp)
			}
			select {
			case op := <-acquiredLock:
				close(releaseMutation)
				t.Fatalf("%s (%q) acquired policyMu.Lock() while EditPerson still held policyMu.RLock()", tc.name, op)
			default:
			}

			mutationReleased.Store(true)
			close(releaseMutation)
			if err := <-editDone; err != nil {
				t.Fatalf("in-flight EditPerson failed: %v", err)
			}
			<-setterDone

			if gotOp := <-acquiredLock; gotOp != tc.wantOp {
				t.Fatalf("unexpected acquired op %q, want %q", gotOp, tc.wantOp)
			}
			if writeLockNotHeld.Load() {
				t.Fatalf("%s did not hold policyMu write lock (TryRLock succeeded)", tc.name)
			}
			if prematureLock.Load() {
				t.Fatalf("%s acquired policyMu.Lock() before EditPerson released policyMu.RLock()", tc.name)
			}
			tc.checkPost(t, svc)
		})
	}
}
