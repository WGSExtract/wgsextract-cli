//go:build !windows

package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

// TestP3S2InaccessibleCatalogBlocksDeletionAndDisablesPreview verifies P0-1:
// an unreadable My Genomes entry folder or inaccessible/symlinked MyGenomesRoot sets
// provenanceIncomplete so PreviewRemovableOutputs disables deletion and BOTH delete routes
// refuse with 409 provenance_incomplete.
func TestP3S2InaccessibleCatalogBlocksDeletionAndDisablesPreview(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root bypasses chmod 0000 directory permissions")
	}
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, true)

	// Readable person folder with a BAM inside wgse/ (fallback would classify it as generated!).
	aliceDir := filepath.Join(allowedRoot, "Alice")
	aliceWgse := filepath.Join(aliceDir, "wgse")
	if err := os.MkdirAll(aliceWgse, 0o755); err != nil {
		t.Fatal(err)
	}
	targetBAM := filepath.Join(aliceWgse, "secret_lab_original.bam")
	writeFile(t, targetBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte("[entry]\nname = \"Alice\"\nkind = \"genome\"\n"))

	// Separate My Genomes entry whose catalog marks targetBAM as origin="lab", then made unreadable!
	hiddenEntry := filepath.Join(allowedRoot, "HiddenEntry")
	if err := os.MkdirAll(hiddenEntry, 0o755); err != nil {
		t.Fatal(err)
	}
	writeFile(t, filepath.Join(hiddenEntry, GenomeConfigFileName), []byte(
		fmt.Sprintf("[entry]\nname = \"Hidden\"\nkind = \"genome\"\n\n[[files]]\npath = %q\nrole = \"alignment\"\norigin = \"lab\"\n", targetBAM),
	))
	if err := os.Chmod(hiddenEntry, 0o000); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(hiddenEntry, 0o755) })

	aliceID := PathID(aliceDir)
	bamID := PathID(targetBAM)

	// 1. Preview MUST disable deletion (DestructiveAllowed == false).
	preview, err := svc.PreviewRemovableOutputs(ctx, aliceID)
	if err != nil {
		t.Fatalf("PreviewRemovableOutputs: %v", err)
	}
	if preview.DestructiveAllowed {
		t.Fatalf("expected DestructiveAllowed=false when an entry directory is inaccessible, got %+v", preview)
	}

	// 2. DeleteOutputs MUST refuse with 409 provenance_incomplete and preserve targetBAM!
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   preview.Version,
		Confirmed: true,
		PersonID:  aliceID,
		FileIDs:   []string{bamID},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "provenance_incomplete" {
		t.Fatalf("expected 409 provenance_incomplete on DeleteOutputs, got: %v", err)
	}
	if _, serr := os.Stat(targetBAM); serr != nil {
		t.Fatalf("targetBAM was deleted despite inaccessible catalog dir: %v", serr)
	}

	// 3. RemovePerson(DeleteOutputs: true) MUST also refuse with 409 provenance_incomplete!
	_, err = svc.RemovePerson(ctx, aliceID, RemovePersonRequest{
		Version:       preview.Version,
		Confirmed:     true,
		DeleteOutputs: true,
		DeleteFileIDs: []string{bamID},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "provenance_incomplete" {
		t.Fatalf("expected 409 provenance_incomplete on RemovePerson(delete_outputs), got: %v", err)
	}
	if _, serr := os.Stat(targetBAM); serr != nil {
		t.Fatalf("targetBAM was deleted by RemovePerson despite inaccessible catalog dir: %v", serr)
	}

	// 4. Also test a symlinked MyGenomesRoot nested inside AllowedRoots!
	_ = os.Chmod(hiddenEntry, 0o755)
	base2 := realTempDir(t)
	root2 := filepath.Join(base2, "root")
	outside := filepath.Join(base2, "outside")
	if err := os.MkdirAll(filepath.Join(root2, "Bob", "wgse"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	mgLink := filepath.Join(root2, "MyGenomes")
	if err := os.Symlink(outside, mgLink); err != nil {
		t.Fatal(err)
	}
	bobBAM := filepath.Join(root2, "Bob", "wgse", "bob.bam")
	writeFile(t, bobBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	svc2 := NewService(Options{
		AllowedRoots:     []string{root2},
		MyGenomesRoot:    mgLink,
		RegistryPath:     filepath.Join(base2, "state", "library.json"),
		AllowDestructive: true,
	})
	bobPrev, err := svc2.PreviewRemovableOutputs(ctx, PathID(filepath.Join(root2, "Bob")))
	if err != nil {
		t.Fatalf("PreviewRemovableOutputs(symlinked mgRoot): %v", err)
	}
	if bobPrev.DestructiveAllowed {
		t.Fatal("expected DestructiveAllowed=false when MyGenomesRoot is a symlink")
	}
	_, err = svc2.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   bobPrev.Version,
		Confirmed: true,
		PersonID:  PathID(filepath.Join(root2, "Bob")),
		FileIDs:   []string{PathID(bobBAM)},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "provenance_incomplete" {
		t.Fatalf("expected 409 provenance_incomplete on symlinked MyGenomesRoot, got: %v", err)
	}
}

// TestP3S2LabProtectionByFilesystemIdentityAndCaseSensitivity verifies P0-3:
//  1. A catalog lab record referring to the same (dev, ino) via a different spelling/hardlink
//     protects both the primary file and sidecar indexes from deletion.
//  2. On a case-sensitive filesystem, two distinct files with different capitalization (different inodes)
//     do NOT falsely collide.
//  3. When a catalog lab path cannot be stat'd (non-ENOENT, e.g. symlink), case-folded alias conservatively blocks deletion.
func TestP3S2LabProtectionByFilesystemIdentityAndCaseSensitivity(t *testing.T) {
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, true)

	aliceDir := filepath.Join(allowedRoot, "Alice")
	wgseDir := filepath.Join(aliceDir, "wgse")
	if err := os.MkdirAll(wgseDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// 1. Same (dev, ino) under different spelling (native on case-insensitive macOS APFS,
	//    modeled via hardlink on case-sensitive filesystems).
	bamUpper := filepath.Join(wgseDir, "Sample.bam")
	bamLowerAlias := filepath.Join(wgseDir, "sample.bam")
	writeFile(t, bamUpper, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	caseInsensitive := false
	if err := os.Link(bamUpper, bamLowerAlias); err != nil {
		if errors.Is(err, os.ErrExist) {
			uInfo, uErr := os.Stat(bamUpper)
			lInfo, lErr := os.Stat(bamLowerAlias)
			if uErr == nil && lErr == nil && os.SameFile(uInfo, lInfo) {
				caseInsensitive = true
			}
		}
		if !caseInsensitive {
			t.Fatalf("hardlink failed: %v", err)
		}
	}

	// 2. On a case-sensitive volume, verify two distinct files differing only in case (different inodes)
	//    do NOT falsely collide; on a case-insensitive volume, use a distinct generated BAM for the
	//    sidecar inode-alias assertion below.
	var genBAM string
	catalogText := "[entry]\nname = \"Alice\"\nkind = \"genome\"\n\n" +
		"[[files]]\npath = \"wgse/sample.bam\"\nrole = \"alignment\"\norigin = \"lab\"\n\n" +
		"[[files]]\npath = \"wgse/lab_index_alias.bai\"\nrole = \"other\"\norigin = \"lab\"\n"
	if !caseInsensitive {
		distinctLab := filepath.Join(wgseDir, "distinct.bam")
		distinctGen := filepath.Join(wgseDir, "DISTINCT.bam")
		writeFile(t, distinctLab, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
		writeFile(t, distinctGen, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@CO\tgen\n"))
		genBAM = distinctGen
		catalogText += "\n[[files]]\npath = \"wgse/distinct.bam\"\nrole = \"alignment\"\norigin = \"lab\"\n"
	} else {
		genBAM = filepath.Join(wgseDir, "generated.bam")
		writeFile(t, genBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@CO\tgen\n"))
	}

	// 3. Sidecar protected by (dev, ino) alias.
	genBAI := genBAM + ".bai"
	baiAlias := filepath.Join(wgseDir, "lab_index_alias.bai")
	writeFile(t, genBAI, []byte("shared-inode-bai"))
	if err := os.Link(genBAI, baiAlias); err != nil {
		t.Fatal(err)
	}

	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte(catalogText))

	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	aliceID := PathID(aliceDir)
	alice := findPerson(snap, aliceID)
	if alice == nil {
		t.Fatal("Alice not found")
	}
	origins := map[string]Origin{}
	for _, f := range alice.Files {
		origins[f.ID] = f.Origin
	}
	// bamUpper shares (dev, ino) with catalogued bamLowerAlias -> MUST be OriginLab!
	if origins[PathID(bamUpper)] != OriginLab {
		t.Fatalf("expected bamUpper protected as lab via (dev, ino), got %q", origins[PathID(bamUpper)])
	}
	// genBAM is a distinct generated inode -> MUST remain OriginGenerated!
	if origins[PathID(genBAM)] != OriginGenerated {
		t.Fatalf("expected genBAM (%s) to stay generated, got %q", filepath.Base(genBAM), origins[PathID(genBAM)])
	}

	// Preview MUST exclude bamUpper and MUST exclude genBAI (protected by inode alias)!
	preview, err := svc.PreviewRemovableOutputs(ctx, aliceID)
	if err != nil {
		t.Fatal(err)
	}
	if len(preview.Files) != 1 || preview.Files[0].ID != PathID(genBAM) {
		t.Fatalf("expected ONLY %s in removable preview, got %+v", filepath.Base(genBAM), preview.Files)
	}
	if len(preview.Files[0].Indexes) != 0 {
		t.Fatalf("expected inode-aliased lab .bai excluded from preview indexes, got %+v", preview.Files[0].Indexes)
	}

	// Direct delete of bamUpper MUST refuse with 403 lab_file_protected!
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snap.Version,
		Confirmed: true,
		FileIDs:   []string{PathID(bamUpper)},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "lab_file_protected" {
		t.Fatalf("expected 403 lab_file_protected on (dev, ino) alias, got: %v", err)
	}
}

// TestP3S2WritersConfineLocksAgainstSymlinksAndFIFOs verifies P1-8:
// 1. Symlinked catalog/workspace folder or symlinked target file creates ZERO lock files outside.
// 2. A FIFO lock entry inside the folder is refused immediately without blocking.
func TestP3S2WritersConfineLocksAgainstSymlinksAndFIFOs(t *testing.T) {
	ctx := context.Background()
	base := realTempDir(t)
	outside := filepath.Join(base, "outside")
	if err := os.MkdirAll(outside, 0o700); err != nil {
		t.Fatal(err)
	}

	// 1. Symlinked folder: WriteGenomeConfigConfined MUST refuse without creating any lock in outside!
	linkedFolder := filepath.Join(base, "linked-entry")
	if err := os.Symlink(outside, linkedFolder); err != nil {
		t.Fatal(err)
	}
	err := WriteGenomeConfigConfined(ctx, &MyGenomesEntry{
		Folder:           linkedFolder,
		Name:             "Escape",
		Kind:             "genome",
		PrimaryBySlot:    map[string]string{},
		PrimaryByPathKey: map[string]string{},
		OriginByPathKey:  map[string]Origin{},
		ExcludedPathKeys: map[string]struct{}{},
	}, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed on symlinked folder, got: %v", err)
	}
	entries, _ := os.ReadDir(outside)
	if len(entries) != 0 {
		t.Fatalf("symlinked folder caused filesystem changes outside: %+v", entries)
	}

	// 2. Symlinked target file inside real folder: creates ZERO lock files in outside!
	realFolder := filepath.Join(base, "real-entry")
	if err := os.MkdirAll(realFolder, 0o700); err != nil {
		t.Fatal(err)
	}
	outsideFile := filepath.Join(outside, "real-target.toml")
	if err := os.Symlink(outsideFile, filepath.Join(realFolder, GenomeConfigFileName)); err != nil {
		t.Fatal(err)
	}
	err = WriteGenomeConfigConfined(ctx, &MyGenomesEntry{
		Folder:           realFolder,
		Name:             "SymlinkTarget",
		Kind:             "genome",
		PrimaryBySlot:    map[string]string{},
		PrimaryByPathKey: map[string]string{},
		OriginByPathKey:  map[string]Origin{},
		ExcludedPathKeys: map[string]struct{}{},
	}, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed on symlinked target, got: %v", err)
	}
	entries, _ = os.ReadDir(outside)
	if len(entries) != 0 {
		t.Fatalf("symlinked genome-config.toml created lock/files in outside target dir: %+v", entries)
	}
	_ = os.Remove(filepath.Join(realFolder, GenomeConfigFileName))

	// 3. FIFO at .genome-config.toml.lock MUST return 403 path_not_allowed immediately without hanging!
	fifoLock := filepath.Join(realFolder, "."+GenomeConfigFileName+".lock")
	if err := syscall.Mkfifo(fifoLock, 0o600); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		done <- WriteGenomeConfigConfined(ctx, &MyGenomesEntry{
			Folder:           realFolder,
			Name:             "FIFO",
			Kind:             "genome",
			PrimaryBySlot:    map[string]string{},
			PrimaryByPathKey: map[string]string{},
			OriginByPathKey:  map[string]Origin{},
			ExcludedPathKeys: map[string]struct{}{},
		}, nil)
	}()
	select {
	case err := <-done:
		if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
			t.Fatalf("expected 403 path_not_allowed on FIFO lock, got: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("WriteGenomeConfigConfined hung on FIFO lock file!")
	}
}
