package library

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestLegacyMigrationRetainsRemovalUntilCatalogSaved(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	root := realTempDir(t)
	folder := filepath.Join(root, "Alice")
	cfg := filepath.Join(folder, GenomeConfigFileName)
	writeFile(t, cfg, []byte("[entry]\nname = 'Alice'\n"))
	lock := filepath.Join(folder, "."+GenomeConfigFileName+".lock")
	if err := os.Mkdir(lock, 0o700); err != nil {
		t.Fatal(err)
	}
	state := realTempDir(t)
	bam := filepath.Join(state, "sample.bam")
	writeFile(t, bam, buildTestBAM(t, "@HD\tVN:1.6\n"))
	registry := filepath.Join(state, "library.json")
	personID, fileID := PathID(folder), PathID(bam)
	data, err := json.Marshal(RegistryFile{
		Revision:    "r1",
		People:      map[string]RegistryPerson{personID: {Removed: true}},
		Assignments: map[string]RegistryAssignment{fileID: {Person: personID, Location: bam}},
	})
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, registry, data)
	migrateLegacyRegistryToMyGenomes(ctx, root, registry, nil)
	res := ReadRegistryFile(ctx, registry, nil)
	if res.File == nil || !res.File.People[personID].Removed || res.File.Assignments[fileID].Person != personID {
		t.Fatal("migration discarded removal or assignment after failed catalog write")
	}
	if err := os.Remove(lock); err != nil {
		t.Fatal(err)
	}
	migrateLegacyRegistryToMyGenomes(ctx, root, registry, nil)
	res = ReadRegistryFile(ctx, registry, nil)
	saved, err := os.ReadFile(cfg)
	if err != nil || !bytes.Contains(saved, []byte("removed = true")) || res.File == nil || len(res.File.People)+len(res.File.Assignments) != 0 {
		t.Fatalf("retry did not migrate removal: catalog=%s err=%v registry=%+v", saved, err, res.File)
	}
}

func TestOverrideDoesNotReactivateSchemalessDetections(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	folder := realTempDir(t)
	bam := filepath.Join(folder, "sample.bam")
	writeFile(t, bam, buildTestBAM(t, "@HD\tVN:1.6\n"))
	dir, err := os.Open(folder)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	fp, err := ComputeFingerprint(dir, filepath.Base(bam))
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(folder, WorkspaceFileName), []byte(fmt.Sprintf(`
[detected."sample.bam"]
fingerprint = %q
[detected."sample.bam".build]
value = "hg19"
version = 4
`, fp)))
	before, stamp := ReadSampleWorkspaceConfined(ctx, dir, folder, true, false, nil)
	if before == nil || !before.Valid || len(before.Detected) != 0 {
		t.Fatalf("unexpected original workspace: %+v", before)
	}
	if err := WriteSampleWorkspaceOverrideConfined(ctx, folder, bam, true, map[string]string{"sex": "Female"}, stamp, nil); err != nil {
		t.Fatal(err)
	}
	after, _ := ReadSampleWorkspaceConfined(ctx, dir, folder, true, false, nil)
	if after == nil || !after.Valid || len(after.Detected) != 0 {
		t.Fatalf("override reactivated stale detections: %+v", after)
	}
}

// TestP3S2CatalogProtectedLabIndexPreservedInPreviewAndDeletion verifies P0-2:
// an index sidecar (.bai) explicitly catalogued as role="other", origin="lab" is excluded
// from PreviewRemovableOutputs and preserved by both DeleteOutputs and RemovePerson.
func TestP3S2CatalogProtectedLabIndexPreservedInPreviewAndDeletion(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, true)

	aliceDir := filepath.Join(allowedRoot, "Alice")
	wgseDir := filepath.Join(aliceDir, "wgse")
	if err := os.MkdirAll(wgseDir, 0o755); err != nil {
		t.Fatal(err)
	}
	genBAM := filepath.Join(wgseDir, "alice_sorted.bam")
	labBAI := genBAM + ".bai"
	genCSI := genBAM + ".csi"
	writeFile(t, genBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, labBAI, []byte("lab-bai-bytes"))
	writeFile(t, genCSI, []byte("gen-csi-bytes"))

	// Explicitly catalog the .bai as role="other", origin="lab".
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte(
		"[entry]\nname = \"Alice\"\nkind = \"genome\"\n\n"+
			"[[files]]\npath = \"wgse/alice_sorted.bam\"\nrole = \"alignment\"\norigin = \"generated\"\n\n"+
			"[[files]]\npath = \"wgse/alice_sorted.bam.bai\"\nrole = \"other\"\norigin = \"lab\"\n",
	))

	aliceID := PathID(aliceDir)
	bamID := PathID(genBAM)

	// 1. Preview MUST include genCSI but MUST NOT include labBAI!
	preview, err := svc.PreviewRemovableOutputs(ctx, aliceID)
	if err != nil {
		t.Fatalf("PreviewRemovableOutputs: %v", err)
	}
	if len(preview.Files) != 1 || preview.Files[0].ID != bamID {
		t.Fatalf("expected 1 removable file (genBAM), got %+v", preview.Files)
	}
	for _, idx := range preview.Files[0].Indexes {
		if idx == labBAI {
			t.Fatalf("PreviewRemovableOutputs included catalog-protected lab .bai: %+v", preview.Files[0].Indexes)
		}
	}
	if len(preview.Files[0].Indexes) != 1 || preview.Files[0].Indexes[0] != genCSI {
		t.Fatalf("expected only genCSI in preview indexes, got %+v", preview.Files[0].Indexes)
	}

	// 2. DeleteOutputs (with preview token) MUST unlink genBAM + genCSI while preserving labBAI!
	delRes, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   preview.Version,
		Confirmed: true,
		PersonID:  aliceID,
		FileIDs:   []string{bamID},
	})
	if err != nil {
		t.Fatalf("DeleteOutputs: %v", err)
	}
	if len(delRes.Deleted) != 2 {
		t.Fatalf("expected 2 deleted paths (bam + csi), got %+v", delRes.Deleted)
	}
	if _, err := os.Stat(genBAM); !os.IsNotExist(err) {
		t.Fatalf("expected genBAM deleted, err=%v", err)
	}
	if _, err := os.Stat(genCSI); !os.IsNotExist(err) {
		t.Fatalf("expected genCSI deleted, err=%v", err)
	}
	if _, err := os.Stat(labBAI); err != nil {
		t.Fatalf("catalog-protected lab .bai was deleted: %v", err)
	}

	// 3. Also verify RemovePerson(DeleteOutputs: true) preserves a catalog-protected lab .bai.
	bobDir := filepath.Join(allowedRoot, "Bob")
	bobWgse := filepath.Join(bobDir, "wgse")
	if err := os.MkdirAll(bobWgse, 0o755); err != nil {
		t.Fatal(err)
	}
	bobBAM := filepath.Join(bobWgse, "bob_sorted.bam")
	bobLabBAI := bobBAM + ".bai"
	writeFile(t, bobBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, bobLabBAI, []byte("bob-lab-bai"))
	writeFile(t, filepath.Join(bobDir, GenomeConfigFileName), []byte(
		"[entry]\nname = \"Bob\"\nkind = \"genome\"\n\n"+
			"[[files]]\npath = \"wgse/bob_sorted.bam.bai\"\nrole = \"other\"\norigin = \"lab\"\n",
	))
	bobID := PathID(bobDir)
	bobPrev, err := svc.PreviewRemovableOutputs(ctx, bobID)
	if err != nil {
		t.Fatalf("PreviewRemovableOutputs(bob): %v", err)
	}
	if len(bobPrev.Files) != 1 || len(bobPrev.Files[0].Indexes) != 0 {
		t.Fatalf("expected bob preview with 0 removable indexes, got %+v", bobPrev.Files)
	}
	if _, err := svc.RemovePerson(ctx, bobID, RemovePersonRequest{
		Version:       bobPrev.Version,
		Confirmed:     true,
		DeleteOutputs: true,
		DeleteFileIDs: []string{PathID(bobBAM)},
	}); err != nil {
		t.Fatalf("RemovePerson(bob): %v", err)
	}
	if _, err := os.Stat(bobLabBAI); err != nil {
		t.Fatalf("RemovePerson deleted catalog-protected lab .bai: %v", err)
	}
}

// TestP3S2UnlistRegistryAssignedFileInCatalogFolderHidesRemotely verifies P0-4:
// unlisting a registry-assigned file located inside a catalog folder (absent from [[files]])
// retains an authoritative hidden visibility record so subsequent REMOTE snapshots hide it.
func TestP3S2UnlistRegistryAssignedFileInCatalogFolderHidesRemotely(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	svc, allowedRoot, stateDir, _ := newMutationTestFixture(t, true, false)

	aliceDir := filepath.Join(allowedRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	bamPath := filepath.Join(aliceDir, "untracked_in_catalog.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	// Catalog exists for Alice, but bamPath is NOT in [[files]].
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"))

	// Compute real browse fingerprint and write a registry assignment assigning bamPath to Bob.
	aliceFD, err := os.Open(aliceDir)
	if err != nil {
		t.Fatal(err)
	}
	fp, _, err := ComputeBrowseFingerprint(aliceFD, "untracked_in_catalog.bam")
	_ = aliceFD.Close()
	if err != nil {
		t.Fatal(err)
	}
	fileID := PathID(bamPath)
	bobID := "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	reg := RegistryFile{
		Revision: "rev-initial",
		Assignments: map[string]RegistryAssignment{
			fileID: {
				Person:      bobID,
				Name:        "Bob",
				Fingerprint: fp,
				Location:    bamPath,
			},
		},
		People: map[string]RegistryPerson{
			bobID: {Name: "Bob", Created: true},
		},
		Visibility: map[string]RegistryVisEntry{},
	}
	rawReg, _ := json.Marshal(reg)
	writeFile(t, filepath.Join(stateDir, "library.json"), rawReg)

	// Confirm initially visible in remote snapshot under Bob.
	remoteBefore, err := svc.Snapshot(ctx, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("remote snapshot before: %v", err)
	}
	foundBefore := false
	for _, p := range remoteBefore.People {
		for _, f := range p.Files {
			if f.ID == fileID {
				foundBefore = true
			}
		}
	}
	if !foundBefore {
		t.Fatalf("expected registry-assigned file visible in remote snapshot before unlist: %+v", remoteBefore)
	}

	// Unlist the file.
	desktopSnap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	rev, err := svc.SetVisibility(ctx, fileID, desktopSnap.Version, true, false)
	if err != nil {
		t.Fatalf("SetVisibility(unlist): %v", err)
	}

	// Subsequent REMOTE snapshot MUST NOT contain the unlisted file anywhere!
	remoteAfter, err := svc.Snapshot(ctx, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatalf("remote snapshot after: %v", err)
	}
	for _, p := range remoteAfter.People {
		for _, f := range p.Files {
			if f.ID == fileID {
				t.Fatalf("unlisted registry-assigned file remained remotely visible under person %s!", p.Name)
			}
		}
	}
	for _, f := range remoteAfter.Unassigned {
		if f.ID == fileID {
			t.Fatalf("unlisted registry-assigned file leaked into remote unassigned!")
		}
	}

	// Desktop snapshot lists it in Unlisted, and restoring makes it remotely visible again.
	desktopAfter, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(desktopAfter.Unlisted) != 1 || desktopAfter.Unlisted[0].ID != fileID {
		t.Fatalf("expected file in desktop Unlisted, got %+v", desktopAfter.Unlisted)
	}
	if _, err := svc.SetVisibility(ctx, fileID, rev.Version, true, true); err != nil {
		t.Fatalf("SetVisibility(restore): %v", err)
	}
	remoteRestored, err := svc.Snapshot(ctx, SnapshotOptions{RedactRemote: true})
	if err != nil {
		t.Fatal(err)
	}
	foundRestored := false
	for _, p := range remoteRestored.People {
		for _, f := range p.Files {
			if f.ID == fileID {
				foundRestored = true
			}
		}
	}
	if !foundRestored {
		t.Fatalf("expected restored file visible in remote snapshot again")
	}
}

// TestP3S2RootRevocationSerializedWithDestructiveMutation verifies P1-5:
// SetAllowedRoots blocks while an in-flight destructive mutation holds policyMu.RLock(),
// and any mutation admitted after SetAllowedRoots sees the revoked root set.
func TestP3S2RootRevocationSerializedWithDestructiveMutation(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	base := realTempDir(t)
	allowedRoot := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceWgse := filepath.Join(allowedRoot, "Alice", "wgse")
	if err := os.MkdirAll(aliceWgse, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	genVCF := filepath.Join(aliceWgse, "sample_called.vcf.gz")
	writeFile(t, genVCF, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))

	inScan := make(chan struct{})
	releaseScan := make(chan struct{})
	release := sync.OnceFunc(func() { close(releaseScan) })
	t.Cleanup(release)
	hookArmed := false

	svc := NewService(Options{
		AllowedRoots:     []string{allowedRoot},
		RegistryPath:     filepath.Join(stateDir, "library.json"),
		AllowDestructive: true,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			if hookArmed && p == genVCF {
				hookArmed = false
				close(inScan)
				<-releaseScan
			}
			return false, nil
		},
	})

	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	vcfID := PathID(genVCF)

	hookArmed = true
	delDone := make(chan error, 1)
	go func() {
		_, derr := svc.DeleteOutputs(ctx, DeleteOutputsRequest{
			Version:   snap.Version,
			Confirmed: true,
			FileIDs:   []string{vcfID},
		})
		delDone <- derr
	}()

	select {
	case <-inScan:
	case err := <-delDone:
		t.Fatalf("DeleteOutputs finished before the scan hook: %v", err)
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for DeleteOutputs to reach the scan hook")
	}
	if svc.policyMu.TryLock() {
		svc.policyMu.Unlock()
		t.Fatal("DeleteOutputs did not hold policyMu.RLock during its scan")
	}
	beforeLock := make(chan string, 1)
	acquiredLock := make(chan string, 1)
	released := make(chan struct{})
	prematureLock := make(chan struct{}, 1)
	writeLockNotHeld := make(chan struct{}, 1)
	svc.onBeforePolicyLock = func(op string) { beforeLock <- op }
	svc.onPolicyLockAcquired = func(op string) {
		if svc.policyMu.TryRLock() {
			svc.policyMu.RUnlock()
			writeLockNotHeld <- struct{}{}
		}
		select {
		case <-released:
		default:
			prematureLock <- struct{}{}
		}
		acquiredLock <- op
	}
	// Start root revocation while DeleteOutputs is mid-scan; it MUST block until DeleteOutputs finishes!
	revokeDone := make(chan struct{})
	go func() {
		svc.SetAllowedRoots([]string{})
		close(revokeDone)
	}()

	select {
	case op := <-beforeLock:
		if op != "roots" {
			t.Fatalf("unexpected policy setter: %q", op)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("root revocation did not reach the policy lock")
	}
	select {
	case <-acquiredLock:
		t.Fatal("root revocation acquired policy lock during DeleteOutputs")
	default:
	}
	close(released)

	release()
	if derr := <-delDone; derr != nil {
		t.Fatalf("in-flight DeleteOutputs failed unexpectedly: %v", derr)
	}
	select {
	case <-revokeDone:
	case <-time.After(2 * time.Second):
		t.Fatal("SetAllowedRoots did not unblock after DeleteOutputs completed")
	}

	svc.onBeforePolicyLock = nil
	svc.onPolicyLockAcquired = nil
	select {
	case op := <-acquiredLock:
		if op != "roots" {
			t.Fatalf("unexpected acquired policy lock: %q", op)
		}
	default:
		t.Fatal("root revocation returned without the acquired-lock hook")
	}
	select {
	case <-prematureLock:
		t.Fatal("root revocation acquired the lock before releasing the mutation")
	default:
	}
	select {
	case <-writeLockNotHeld:
		t.Fatal("root revocation did not hold the policy write lock")
	default:
	}

	// Subsequent mutation after root revocation sees empty roots and refuses.
	genVCF2 := filepath.Join(aliceWgse, "sample2_called.vcf.gz")
	writeFile(t, genVCF2, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	snapEmpty, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snapEmpty.Version,
		Confirmed: true,
		FileIDs:   []string{PathID(genVCF2)},
	}); err == nil {
		t.Fatal("expected DeleteOutputs to refuse after root revocation")
	}
	if _, serr := os.Stat(genVCF2); serr != nil {
		t.Fatalf("genVCF2 should not have been deleted after root revocation: %v", serr)
	}

	// Adding stateDir into AllowedRoots makes subsequent mutations fail with 403 library_read_only.
	svc.SetAllowedRoots([]string{allowedRoot, stateDir})
	snapRO, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snapRO.Version,
		Confirmed: true,
		FileIDs:   []string{PathID(genVCF2)},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
		t.Fatalf("expected 403 library_read_only when stateDir is inside allowed roots, got: %v", err)
	}
}

// TestP3S2SeparateMyGenomesRootScansWithoutBrowseAndEmptyRegistryRefuses verifies P1-7:
// 1. A separate MyGenomesRoot participates in inventory and lab provenance without becoming browsable.
// 2. With empty RegistryPath and no MyGenomesRoot, registry-only edits fail with 403 library_read_only.
func TestP3S2SeparateMyGenomesRootScansWithoutBrowseAndEmptyRegistryRefuses(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	base := realTempDir(t)
	allowedRoot := filepath.Join(base, "allowed")
	mgRoot := filepath.Join(base, "mygenomes-separate")
	stateDir := filepath.Join(base, "state")
	if err := os.MkdirAll(filepath.Join(allowedRoot, "wgse"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(mgRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}

	bamPath := filepath.Join(allowedRoot, "wgse", "protected_origin.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	// Catalog inside separate mgRoot marks bamPath in allowedRoot/wgse as lab!
	entryDir := filepath.Join(mgRoot, "ExistingPerson")
	if err := os.MkdirAll(entryDir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(entryDir, GenomeConfigFileName), []byte(
		fmt.Sprintf("[entry]\nname = \"Existing\"\nkind = \"genome\"\n\n[[files]]\npath = %q\nrole = \"alignment\"\norigin = \"lab\"\n", bamPath),
	))

	svc := NewService(Options{
		AllowedRoots:     []string{allowedRoot},
		MyGenomesRoot:    mgRoot,
		RegistryPath:     filepath.Join(stateDir, "library.json"),
		AllowDestructive: true,
	})

	// 1. Inventory sees ExistingPerson AND marks bamPath as lab!
	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(snap.People) != 1 || snap.People[0].Name != "Existing" {
		t.Fatalf("expected Existing person from separate MyGenomesRoot, got %+v", snap.People)
	}
	if len(snap.People[0].Files) != 1 || snap.People[0].Files[0].Origin != OriginLab {
		t.Fatalf("expected lab origin from separate MyGenomesRoot catalog, got %+v", snap.People[0].Files)
	}

	// 2. DeleteOutputs refuses bamPath with 403 lab_file_protected!
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snap.Version,
		Confirmed: true,
		FileIDs:   []string{PathID(bamPath)},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "lab_file_protected" {
		t.Fatalf("expected 403 lab_file_protected from separate MyGenomesRoot catalog, got %v", err)
	}

	// 3. CreatePerson writes into mgRoot AND is immediately visible in Snapshot!
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{
		Version: snap.Version,
		Name:    "Created In Separate MG",
	})
	if err != nil {
		t.Fatalf("CreatePerson: %v", err)
	}
	snap2, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if findPerson(snap2, created.PersonID) == nil {
		t.Fatalf("person created in separate MyGenomesRoot was not discovered by inventory: %+v", snap2.People)
	}

	// 4. Browse MUST NOT expose separate mgRoot!
	browseRoots, err := svc.Browse(ctx, "", "", false)
	if err != nil {
		t.Fatal(err)
	}
	if len(browseRoots.Entries) != 1 || browseRoots.Entries[0].Root != PathID(allowedRoot) {
		t.Fatalf("Browse leaked separate MyGenomesRoot: %+v", browseRoots.Entries)
	}
	if _, err := svc.Browse(ctx, PathID(mgRoot), "", false); err == nil {
		t.Fatal("Browse allowed listing separate MyGenomesRoot directly!")
	}

	// 5. Service with empty RegistryPath and empty MyGenomesRoot refuses registry-only edits with 403 library_read_only!
	roSvc := NewService(Options{
		AllowedRoots: []string{allowedRoot},
	})
	roSnap, err := roSvc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	_, err = roSvc.CreatePerson(ctx, CreatePersonRequest{
		Version: roSnap.Version,
		Name:    "Should Fail",
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
		t.Fatalf("expected 403 library_read_only with no backing store, got: %v", err)
	}
	_, err = roSvc.SetFileOrigin(ctx, PathID(bamPath), roSnap.Version, OriginLab)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
		t.Fatalf("expected 403 library_read_only on SetFileOrigin with no backing store, got: %v", err)
	}
}

// TestP3S2WritersDetectConcurrentChangesUnderLock verifies P1-9:
// catalog, registry, and workspace writers compare loaded stamp/revision (including expected
// absence) under lock and return 409 library_changed instead of silently overwriting concurrent edits.
func TestP3S2WritersDetectConcurrentChangesUnderLock(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	base := realTempDir(t)
	folder := filepath.Join(base, "Alice")
	stateDir := filepath.Join(base, "state")
	if err := os.MkdirAll(folder, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	cfgPath := filepath.Join(folder, GenomeConfigFileName)
	writeFile(t, cfgPath, []byte("[entry]\nname = \"Alice v0\"\nkind = \"genome\"\n"))

	// 1. Catalog lost-update detection.
	dirFD, err := os.Open(folder)
	if err != nil {
		t.Fatal(err)
	}
	res1, _ := ReadGenomeConfigConfined(ctx, dirFD, folder, nil)
	res2, _ := ReadGenomeConfigConfined(ctx, dirFD, folder, nil)
	_ = dirFD.Close()

	res1.Entry.Name = "Alice Writer 1"
	if err := WriteGenomeConfigConfined(ctx, res1.Entry, nil); err != nil {
		t.Fatalf("first catalog write failed: %v", err)
	}
	res2.Entry.Name = "Alice Writer 2 (stale)"
	err = WriteGenomeConfigConfined(ctx, res2.Entry, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on stale catalog write, got: %v", err)
	}
	gotCfg, _ := os.ReadFile(cfgPath)
	if !strings.Contains(string(gotCfg), "Alice Writer 1") {
		t.Fatalf("first writer's catalog change was lost: %s", string(gotCfg))
	}

	// Expected-absence mismatch on catalog.
	absentEntry := &MyGenomesEntry{
		Folder:           folder,
		Name:             "Expect Absent",
		Kind:             "genome",
		PrimaryBySlot:    map[string]string{},
		PrimaryByPathKey: map[string]string{},
		OriginByPathKey:  map[string]Origin{},
		ExcludedPathKeys: map[string]struct{}{},
		ConfigStamp:      nil,
	}
	err = WriteGenomeConfigConfined(ctx, absentEntry, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed when expecting absent catalog, got: %v", err)
	}

	// 2. Registry lost-update detection (including expected absence).
	regPath := filepath.Join(stateDir, "library.json")
	regA := &RegistryFile{
		Revision:    "rev-1",
		Assignments: map[string]RegistryAssignment{},
		People:      map[string]RegistryPerson{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {Name: "First", Created: true}},
		Visibility:  map[string]RegistryVisEntry{},
	}
	stamp1, err := WriteRegistryFileConfined(ctx, regPath, regA, nil, "", nil)
	if err != nil {
		t.Fatalf("initial registry write failed: %v", err)
	}
	// Another writer expecting absence MUST get 409 library_changed!
	regAbsent := &RegistryFile{Revision: "rev-absent"}
	_, err = WriteRegistryFileConfined(ctx, regPath, regAbsent, nil, "", nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed when expecting absent registry, got: %v", err)
	}
	// Writer B updates from rev-1 -> rev-2.
	regB := &RegistryFile{
		Revision:    "rev-2",
		Assignments: map[string]RegistryAssignment{},
		People:      map[string]RegistryPerson{"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": {Name: "Second", Created: true}},
		Visibility:  map[string]RegistryVisEntry{},
	}
	if _, err := WriteRegistryFileConfined(ctx, regPath, regB, stamp1, "rev-1", nil); err != nil {
		t.Fatalf("second registry write failed: %v", err)
	}
	// Stale Writer C trying to overwrite using old (stamp1, rev-1) MUST get 409 library_changed!
	regC := &RegistryFile{Revision: "rev-3"}
	_, err = WriteRegistryFileConfined(ctx, regPath, regC, stamp1, "rev-1", nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on stale registry write, got: %v", err)
	}
	gotReg, _ := os.ReadFile(regPath)
	if !strings.Contains(string(gotReg), `"Second"`) {
		t.Fatalf("concurrent registry write was lost: %s", string(gotReg))
	}

	// 3. Workspace lost-update detection.
	bamPath := filepath.Join(folder, "sample.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	if err := WriteSampleWorkspaceOverrideConfined(ctx, folder, bamPath, true, map[string]string{"sex": "Female"}, nil, nil); err != nil {
		t.Fatalf("initial workspace write failed: %v", err)
	}
	// Expecting absent workspace now MUST return 409 library_changed.
	err = WriteSampleWorkspaceOverrideConfined(ctx, folder, bamPath, true, map[string]string{"sex": "Male"}, nil, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on concurrent workspace write, got: %v", err)
	}
}

// TestP3S2DirectDeleteBindsSidecarsToReviewedPlan verifies P1-11:
// 1. Replacing or creating a sidecar between PreviewRemovableOutputs and DeleteOutputs returns 409 library_changed.
// 2. Calling DeleteOutputs with ordinary library.Version (no plan token) leaves unreviewed sidecars untouched.
func TestP3S2DirectDeleteBindsSidecarsToReviewedPlan(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, true)

	aliceDir := filepath.Join(allowedRoot, "Alice")
	wgseDir := filepath.Join(aliceDir, "wgse")
	if err := os.MkdirAll(wgseDir, 0o755); err != nil {
		t.Fatal(err)
	}
	vcf1 := filepath.Join(wgseDir, "first_called.vcf.gz")
	tbi1 := vcf1 + ".tbi"
	vcf2 := filepath.Join(wgseDir, "second_called.vcf.gz")
	tbi2 := vcf2 + ".tbi"
	writeFile(t, vcf1, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	writeFile(t, tbi1, []byte("original-tbi"))
	writeFile(t, vcf2, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	writeFile(t, tbi2, []byte("unreviewed-tbi"))
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"))

	aliceID := PathID(aliceDir)
	id1 := PathID(vcf1)
	id2 := PathID(vcf2)

	// 1. Review preview, then replace tbi1 before calling DeleteOutputs -> MUST return 409 library_changed!
	preview, err := svc.PreviewRemovableOutputs(ctx, aliceID)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, tbi1, []byte("replaced-tbi-with-different-size-and-stamp"))
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   preview.Version,
		Confirmed: true,
		PersonID:  aliceID,
		FileIDs:   []string{id1},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed after sidecar replacement, got: %v", err)
	}
	if _, serr := os.Stat(vcf1); serr != nil {
		t.Fatalf("vcf1 must remain untouched on sidecar mismatch: %v", serr)
	}
	if _, serr := os.Stat(tbi1); serr != nil {
		t.Fatalf("replaced tbi1 must remain untouched on sidecar mismatch: %v", serr)
	}

	// 2. Direct DeleteOutputs with ordinary lib.Version (not preview token) leaves unreviewed tbi2 untouched!
	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	delRes, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snap.Version,
		Confirmed: true,
		FileIDs:   []string{id2},
	})
	if err != nil {
		t.Fatalf("DeleteOutputs with ordinary lib.Version: %v", err)
	}
	if len(delRes.Deleted) != 1 || delRes.Deleted[0] != vcf2 {
		t.Fatalf("expected only primary vcf2 deleted when sidecars unreviewed, got %+v", delRes.Deleted)
	}
	if _, serr := os.Stat(vcf2); !os.IsNotExist(serr) {
		t.Fatalf("expected vcf2 deleted, err=%v", serr)
	}
	if _, serr := os.Stat(tbi2); serr != nil {
		t.Fatalf("unreviewed sidecar tbi2 MUST remain untouched: %v", serr)
	}
}

// TestP3S2OnlineOnlyCatalogRefusesMutationsWithoutPanicOrPartialWrite verifies P1-12:
// a local genome file inside a folder with an online-only genome-config.toml causes every
// mutation handler to return 409 online_only without panicking or writing other catalogs.
func TestP3S2OnlineOnlyCatalogRefusesMutationsWithoutPanicOrPartialWrite(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	base := realTempDir(t)
	allowedRoot := filepath.Join(base, "genomes")
	stateDir := filepath.Join(base, "state")
	aliceDir := filepath.Join(allowedRoot, "Alice")
	bobDir := filepath.Join(allowedRoot, "Bob")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(bobDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}

	aliceCfg := filepath.Join(aliceDir, GenomeConfigFileName)
	bobCfg := filepath.Join(bobDir, GenomeConfigFileName)
	aliceBAM := filepath.Join(aliceDir, "alice.bam")
	writeFile(t, aliceCfg, []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"))
	writeFile(t, bobCfg, []byte("[entry]\nname = \"Bob\"\nkind = \"genome\"\n"))
	writeFile(t, aliceBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	bobOrigBytes, _ := os.ReadFile(bobCfg)

	svc := NewService(Options{
		AllowedRoots:  []string{allowedRoot},
		MyGenomesRoot: allowedRoot,
		RegistryPath:  filepath.Join(stateDir, "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(aliceCfg), nil
		},
	})

	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	aliceID := PathID(aliceDir)
	bobID := PathID(bobDir)
	bamID := PathID(aliceBAM)

	assertOnlineOnly := func(op string, err error) {
		t.Helper()
		if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "online_only" {
			t.Fatalf("%s: expected 409 online_only, got %v", op, err)
		}
	}

	_, err = svc.EditPerson(ctx, aliceID, EditPersonRequest{Version: snap.Version, Name: "Alice 2"})
	assertOnlineOnly("EditPerson", err)

	_, err = svc.SetPrimary(ctx, aliceID, SetPrimaryRequest{Version: snap.Version, FileID: bamID})
	assertOnlineOnly("SetPrimary", err)

	_, err = svc.SetVisibility(ctx, bamID, snap.Version, true, false)
	assertOnlineOnly("SetVisibility(unlist)", err)

	_, err = svc.SetFileOrigin(ctx, bamID, snap.Version, OriginGenerated)
	assertOnlineOnly("SetFileOrigin", err)

	_, err = svc.MoveFilePerson(ctx, bamID, MoveFilePersonRequest{Version: snap.Version, PersonID: bobID})
	assertOnlineOnly("MoveFilePerson(from online-only source)", err)

	_, err = svc.RemovePerson(ctx, aliceID, RemovePersonRequest{Version: snap.Version, Confirmed: true})
	assertOnlineOnly("RemovePerson", err)

	sel, err := svc.ResolveGenomeSelection(ctx, PathID(allowedRoot), "Alice/alice.bam")
	if err != nil {
		t.Fatalf("ResolveGenomeSelection: %v", err)
	}
	_, err = svc.Register(ctx, RegisterRequest{
		Version:     snap.Version,
		FileVersion: sel.FileVersion,
		Root:        PathID(allowedRoot),
		Path:        "Alice/alice.bam",
		PersonID:    aliceID,
	})
	assertOnlineOnly("Register(into online-only target)", err)

	// Verify Bob's catalog was NOT partially modified by MoveFilePerson!
	bobAfterBytes, _ := os.ReadFile(bobCfg)
	if !bytes.Equal(bobOrigBytes, bobAfterBytes) {
		t.Fatalf("Bob's catalog was partially modified despite online-only source catalog:\n%s", string(bobAfterBytes))
	}
}

// TestP3S2FactOverridesRevisionStaleDiscardAndInferredFolder verifies P1-13:
// 1. Platform-only edit advances library.Version so a conflicting edit with old version gets 409 library_changed.
// 2. Replacing a file and editing platform discards stale sex override from the old fingerprint.
// 3. Editing sex in a plain inferred person folder (not a catalog or MyGenomes folder) takes effect on read.
func TestP3S2FactOverridesRevisionStaleDiscardAndInferredFolder(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, false, false)

	// Plain inferred person folder (no genome-config.toml, MyGenomesRoot == "").
	personDir := filepath.Join(allowedRoot, "Jane Doe")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	bamPath := filepath.Join(personDir, "jane.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	bamID := PathID(bamPath)

	snap0, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}

	// 1. Platform-only edit MUST advance lib.Version!
	plat1 := "Illumina"
	rev1, err := svc.SetFileFactOverrides(ctx, bamID, SetFileFactsRequest{
		Version:  snap0.Version,
		Platform: &plat1,
	})
	if err != nil {
		t.Fatalf("SetFileFactOverrides(platform): %v", err)
	}
	if rev1.Version == snap0.Version {
		t.Fatalf("platform-only edit did not advance library version (%s)", rev1.Version)
	}
	// Conflicting platform edit with old snap0.Version MUST fail with 409 library_changed!
	plat2 := "PacBio"
	_, err = svc.SetFileFactOverrides(ctx, bamID, SetFileFactsRequest{
		Version:  snap0.Version,
		Platform: &plat2,
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on conflicting platform edit, got: %v", err)
	}

	// 2. Sex override in plain inferred person folder MUST be written per-file and visible on read!
	sexFemale := "Female"
	rev2, err := svc.SetFileFactOverrides(ctx, bamID, SetFileFactsRequest{
		Version: rev1.Version,
		Sex:     &sexFemale,
	})
	if err != nil {
		t.Fatalf("SetFileFactOverrides(sex in plain folder): %v", err)
	}
	snapSex, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(snapSex.People) != 1 || len(snapSex.People[0].Files) != 1 || snapSex.People[0].Files[0].Sex != "Female" {
		t.Fatalf("sex override in plain inferred person folder had no effect on read: %+v", snapSex.People)
	}
	if snapSex.Version != rev2.Version {
		t.Fatalf("version mismatch after sex override")
	}

	// 3. Replace bamPath with different content (new fingerprint), then edit platform only:
	// stale "Female" sex override from the old sample MUST be discarded, NOT revived!
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@RG\tID:new-sample\tSM:other\n"))
	snapReplaced, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if snapReplaced.People[0].Files[0].Sex != "" {
		t.Fatalf("expected old sex override ignored after replacement, got %q", snapReplaced.People[0].Files[0].Sex)
	}
	platNew := "ONT"
	if _, err := svc.SetFileFactOverrides(ctx, bamID, SetFileFactsRequest{
		Version:  snapReplaced.Version,
		Platform: &platNew,
	}); err != nil {
		t.Fatalf("SetFileFactOverrides(platform on replacement): %v", err)
	}
	snapAfterPlat, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if snapAfterPlat.People[0].Files[0].Sex != "" {
		t.Fatalf("editing platform revived stale sex override %q for replaced sample!", snapAfterPlat.People[0].Files[0].Sex)
	}
}

// TestP3S2WritersRejectOversizedTOMLAndPreserveOriginal verifies P1-14:
// near-1-MiB catalog and workspace edits that would exceed MaxCatalogBytes / MaxWorkspaceBytes
// are rejected before replacement and preserve the original file intact.
func TestP3S2WritersRejectOversizedTOMLAndPreserveOriginal(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	base := realTempDir(t)
	folder := filepath.Join(base, "Big")
	if err := os.MkdirAll(folder, 0o755); err != nil {
		t.Fatal(err)
	}
	bamPath := filepath.Join(folder, "sample.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	// 1. Near-1-MiB genome-config.toml.
	cfgPath := filepath.Join(folder, GenomeConfigFileName)
	bigPad := strings.Repeat("x", int(MaxCatalogBytes)-120)
	origCfg := []byte(fmt.Sprintf("[entry]\nname = \"Big\"\nkind = \"genome\"\nnote = %q\n", bigPad))
	if int64(len(origCfg)) > MaxCatalogBytes {
		t.Fatalf("test fixture origCfg already exceeds limit: %d", len(origCfg))
	}
	writeFile(t, cfgPath, origCfg)

	dirFD, err := os.Open(folder)
	if err != nil {
		t.Fatal(err)
	}
	catRes, _ := ReadGenomeConfigConfined(ctx, dirFD, folder, nil)
	_ = dirFD.Close()
	if catRes.Entry == nil || catRes.Unreadable {
		t.Fatalf("expected near-limit catalog readable, got %+v", catRes)
	}
	catRes.Entry.Note = bigPad + strings.Repeat("y", 200)
	err = WriteGenomeConfigConfined(ctx, catRes.Entry, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 {
		t.Fatalf("expected 409 on oversized catalog write, got: %v", err)
	}
	afterCfg, _ := os.ReadFile(cfgPath)
	if !bytes.Equal(origCfg, afterCfg) {
		t.Fatal("original catalog was modified on overflow!")
	}

	// 2. Near-1-MiB wgsextract.sample.toml (overflow including sampleWorkspaceHeader).
	wsPath := filepath.Join(folder, WorkspaceFileName)
	wsPad := strings.Repeat("z", int(MaxWorkspaceBytes)-len(sampleWorkspaceHeader)-40)
	origWS := []byte(fmt.Sprintf("schema = %q\n\n[outputs]\n[outputs.pad]\ndata = %q\n", WorkspaceSchemaID, wsPad))
	if int64(len(origWS)) > MaxWorkspaceBytes {
		t.Fatalf("test fixture origWS already exceeds limit: %d", len(origWS))
	}
	writeFile(t, wsPath, origWS)

	dirFD, err = os.Open(folder)
	if err != nil {
		t.Fatal(err)
	}
	wsRead, wsStamp := ReadSampleWorkspaceConfined(ctx, dirFD, folder, true, false, nil)
	_ = dirFD.Close()
	if wsRead == nil || !wsRead.Valid || wsStamp == nil {
		t.Fatalf("expected near-limit workspace readable, got %+v", wsRead)
	}
	err = WriteSampleWorkspaceOverrideConfined(ctx, folder, bamPath, true, map[string]string{"sex": "Female", "platform": "Illumina-NovaSeq-6000"}, wsStamp, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 {
		t.Fatalf("expected 409 on oversized workspace write, got: %v", err)
	}
	afterWS, _ := os.ReadFile(wsPath)
	if !bytes.Equal(origWS, afterWS) {
		t.Fatal("original workspace was modified on overflow!")
	}
}

// TestP3S2P2UnlinkDerivesFromPathAndRegistrationReplayCleared verifies P2-1, P2-3, and P2-4.
func TestP3S2P2UnlinkDerivesFromPathAndRegistrationReplayCleared(t *testing.T) {
	t.Parallel()
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, false, true)

	// P2-1: UnlinkVerifiedFile derives root/parts from target.Path, ignoring forged target.Root/target.Parts.
	dirA := filepath.Join(allowedRoot, "a")
	dirB := filepath.Join(allowedRoot, "b")
	if err := os.MkdirAll(dirA, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dirB, 0o755); err != nil {
		t.Fatal(err)
	}
	fileA := filepath.Join(dirA, "real_target.txt")
	fileB := filepath.Join(dirB, "innocent.txt")
	writeFile(t, fileA, []byte("delete-me"))
	writeFile(t, fileB, []byte("keep-me"))

	vfA, err := VerifyRegularFileInRoots(fileA, []string{allowedRoot})
	if err != nil {
		t.Fatal(err)
	}
	// Forge Root/Parts to point at fileB while Path points at fileA!
	forged := VerifiedFile{
		Root:  allowedRoot,
		Parts: []string{"b", "innocent.txt"},
		Path:  fileA,
		Stamp: vfA.Stamp,
	}
	if err := UnlinkVerifiedFile(forged, []string{allowedRoot}, &vfA.Stamp); err != nil {
		t.Fatalf("UnlinkVerifiedFile: %v", err)
	}
	if _, err := os.Stat(fileA); !os.IsNotExist(err) {
		t.Fatalf("expected fileA deleted, err=%v", err)
	}
	if _, err := os.Stat(fileB); err != nil {
		t.Fatalf("forged Parts caused innocent fileB to be deleted: %v", err)
	}

	// P2-4: Registration replay works immediately, then is cleared by any intervening edit!
	bamPath := filepath.Join(allowedRoot, "inbox", "replay.bam")
	if err := os.MkdirAll(filepath.Dir(bamPath), 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	snap0, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	sel, err := svc.ResolveGenomeSelection(ctx, PathID(allowedRoot), "inbox/replay.bam")
	if err != nil {
		t.Fatal(err)
	}
	regReq := RegisterRequest{
		Version:     snap0.Version,
		FileVersion: sel.FileVersion,
		Root:        PathID(allowedRoot),
		Path:        "inbox/replay.bam",
		Name:        "Alice",
	}
	rec1, err := svc.Register(ctx, regReq)
	if err != nil {
		t.Fatalf("Register 1: %v", err)
	}
	// Immediate idempotent replay succeeds.
	rec2, err := svc.Register(ctx, regReq)
	if err != nil || rec2.PersonID != rec1.PersonID || rec2.Version != rec1.Version {
		t.Fatalf("immediate Register replay failed: %+v vs %+v err=%v", rec2, rec1, err)
	}
	// Intervening mutation moves file to Bob -> clears registration receipt.
	moved, err := svc.MoveFilePerson(ctx, rec1.FileID, MoveFilePersonRequest{
		Version: rec1.Version,
		Name:    "Bob",
	})
	if err != nil {
		t.Fatalf("MoveFilePerson: %v", err)
	}
	if moved.PersonID == rec1.PersonID {
		t.Fatal("expected file moved to new person Bob")
	}
	// Replaying old Register request MUST fail with 409 library_changed instead of reporting obsolete Alice!
	_, err = svc.Register(ctx, regReq)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on stale Register replay after move, got: %v", err)
	}
}
