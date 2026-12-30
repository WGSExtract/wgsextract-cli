package library

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func newMutationTestFixture(t *testing.T, withMyGenomes bool, allowDestructive bool) (svc *Service, allowedRoot, stateDir, mgRoot string) {
	t.Helper()
	base := realTempDir(t)
	allowedRoot = filepath.Join(base, "genomes")
	stateDir = filepath.Join(base, "state")
	if err := os.MkdirAll(allowedRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if withMyGenomes {
		mgRoot = allowedRoot
	}
	svc = NewService(Options{
		AllowedRoots:     []string{allowedRoot},
		MyGenomesRoot:    mgRoot,
		RegistryPath:     filepath.Join(stateDir, "library.json"),
		AllowDestructive: allowDestructive,
	})
	return svc, allowedRoot, stateDir, mgRoot
}

func TestPersonLifecycleAndOptimisticConcurrency(t *testing.T) {
	ctx := context.Background()
	svc, _, _, _ := newMutationTestFixture(t, true, false)

	snap0, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 0: %v", err)
	}
	if len(snap0.People) != 0 {
		t.Fatalf("expected 0 people initially, got %d", len(snap0.People))
	}

	// Create person in MyGenomes mode.
	created, err := svc.CreatePerson(ctx, CreatePersonRequest{
		Version:      snap0.Version,
		Name:         "Ada Lovelace",
		Note:         "30x WGS",
		Relationship: "Self",
	})
	if err != nil {
		t.Fatalf("CreatePerson: %v", err)
	}
	if created.PersonID == "" || created.Version == "" || created.Version == snap0.Version {
		t.Fatalf("unexpected CreatePerson result: %+v", created)
	}

	// Stale version MUST fail with 409 library_changed.
	if _, err := svc.CreatePerson(ctx, CreatePersonRequest{
		Version: snap0.Version,
		Name:    "Stale Person",
	}); err == nil {
		t.Fatal("expected 409 library_changed on stale version")
	} else if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed, got %v", err)
	}

	// Immediate cache invalidation: next Snapshot reflects new person without manual Invalidate().
	snap1, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 1: %v", err)
	}
	if snap1.Version != created.Version {
		t.Fatalf("snapshot version %q != created version %q", snap1.Version, created.Version)
	}
	if len(snap1.People) != 1 || snap1.People[0].Name != "Ada Lovelace" || snap1.People[0].Note != "30x WGS" || snap1.People[0].Relationship != "Self" {
		t.Fatalf("unexpected person after create: %+v", snap1.People)
	}

	// Edit person metadata (writes genome-config.toml atomically).
	edited, err := svc.EditPerson(ctx, created.PersonID, EditPersonRequest{
		Version:         snap1.Version,
		Name:            "Ada King",
		Note:            "Updated note",
		HasNote:         true,
		Relationship:    "Founder",
		HasRelationship: true,
		FirstTested:     "2024-05-01",
		HasFirstTested:  true,
	})
	if err != nil {
		t.Fatalf("EditPerson: %v", err)
	}
	snap2, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 2: %v", err)
	}
	if len(snap2.People) != 1 || snap2.People[0].Name != "Ada King" || snap2.People[0].FirstTested != "2024-05-01" {
		t.Fatalf("unexpected person after edit: %+v", snap2.People)
	}

	// Remove person (confirmed: true).
	removed, err := svc.RemovePerson(ctx, created.PersonID, RemovePersonRequest{
		Version:   edited.Version,
		Confirmed: true,
	})
	if err != nil {
		t.Fatalf("RemovePerson: %v", err)
	}
	snap3, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 3: %v", err)
	}
	if snap3.Version != removed.Version || len(snap3.People) != 0 {
		t.Fatalf("expected 0 people after remove, got %+v", snap3.People)
	}
}

func TestOwnershipEditsBeyondFileLimit(t *testing.T) {
	const claim = "[[files]]\npath = \"../sample.vcf\"\nrole = \"vcf\"\n"
	for _, operation := range []string{"move", "register"} {
		for _, tc := range []struct {
			name, catalog, wantCode string
		}{
			{"claimed", claim, ""},
			{"unclaimed", "[entry]\nname = \"Other\"\n", ""},
			{"unreadable", "[entry\n", "library_truncated"},
			{"online", claim, "library_truncated"},
			{"hidden", claim + "hidden = true\n", "file_unlisted"},
		} {
			t.Run(operation+"/"+tc.name, func(t *testing.T) {
				ctx := t.Context()
				base := realTempDir(t)
				root := filepath.Join(base, "people")
				file := filepath.Join(root, "sample.vcf")
				source := filepath.Join(root, "Original", GenomeConfigFileName)
				dest := filepath.Join(root, "New", GenomeConfigFileName)
				writeFile(t, file, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))
				writeFile(t, source, []byte(tc.catalog))
				opts := Options{
					AllowedRoots:  []string{root},
					MyGenomesRoot: root,
					RegistryPath:  filepath.Join(base, "state", "library.json"),
					MaxFiles:      1,
				}
				if tc.name == "claimed" {
					opts.MaxFiles = MaxFiles
					for i := 0; i < MaxFiles; i++ {
						writeFile(t, filepath.Join(root, fmt.Sprintf("z%04d.fastq", i)), []byte("@sample\nACGT\n+\nIIII\n"))
					}
				}
				if tc.name == "online" {
					opts.IsOnlineOnlyPath = func(_ context.Context, path string) (bool, error) {
						return path == source, nil
					}
				}
				// The previous receipt ties this otherwise unreadable external
				// catalog to the selected file even though the listing omitted it.
				var registry []byte
				if tc.wantCode == "library_truncated" {
					registry = fmt.Appendf(nil, `{"registration":{"file_id":%q,"person_id":%q}}`, PathID(file), PathID(filepath.Dir(source)))
					writeFile(t, opts.RegistryPath, registry)
				}
				svc := NewService(opts)
				defer svc.Close()
				lib, err := svc.Snapshot(ctx, SnapshotOptions{})
				if err != nil {
					t.Fatal(err)
				}
				if !lib.Truncated || len(lib.Unassigned) != opts.MaxFiles || len(lib.People) != 0 ||
					!slices.ContainsFunc(lib.Unassigned, func(f LibraryFile) bool { return f.ID == PathID(file) }) {
					t.Fatalf("expected loose sample.vcf but no catalog: truncated=%v unassigned=%d people=%d", lib.Truncated, len(lib.Unassigned), len(lib.People))
				}
				if operation == "move" {
					_, err = svc.MoveFilePerson(ctx, PathID(file), MoveFilePersonRequest{Version: lib.Version, Name: "New"})
				} else {
					sel, selErr := svc.ResolveGenomeSelection(ctx, PathID(root), "sample.vcf")
					if selErr != nil {
						t.Fatal(selErr)
					}
					_, err = svc.Register(ctx, RegisterRequest{
						Version: lib.Version, Name: "New", Root: PathID(root), Path: "sample.vcf", FileVersion: sel.FileVersion,
					})
				}
				if tc.wantCode != "" {
					if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != tc.wantCode {
						t.Errorf("expected 409 %s, got %v", tc.wantCode, err)
					} else if tc.wantCode == "library_truncated" && !strings.Contains(ae.Message, GenomeConfigFileName) {
						t.Errorf("missing catalog in error: %v", err)
					}
					if _, err := os.Stat(filepath.Dir(dest)); !os.IsNotExist(err) {
						t.Errorf("refused edit created a destination: %v", err)
					}
					if data, err := os.ReadFile(opts.RegistryPath); string(data) != string(registry) || (registry == nil && !os.IsNotExist(err)) {
						t.Errorf("refused edit changed registry: %q, %v", data, err)
					}
					if data, err := os.ReadFile(source); err != nil || string(data) != tc.catalog {
						t.Fatalf("original catalog changed: %q, %v", data, err)
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				for path, want := range map[string]bool{source: false, dest: true} {
					data, err := os.ReadFile(path)
					if err != nil || strings.Contains(string(data), "sample.vcf") != want {
						t.Errorf("expected %s to claim file=%t: %q, %v", path, want, data, err)
					}
				}
			})
		}
	}
}

func TestOwnershipDestinationBeyondFileLimit(t *testing.T) {
	ctx := t.Context()
	base := realTempDir(t)
	root := filepath.Join(base, "people")
	for _, name := range []string{"one.fastq", "two.fastq"} {
		writeFile(t, filepath.Join(root, name), []byte("@sample\nACGT\n+\nIIII\n"))
	}
	svc := NewService(Options{AllowedRoots: []string{root}, MyGenomesRoot: root, RegistryPath: filepath.Join(base, "state", "library.json"), MaxFiles: 1})
	defer svc.Close()
	lib, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	first, err := svc.MoveFilePerson(ctx, PathID(filepath.Join(root, "one.fastq")), MoveFilePersonRequest{Version: lib.Version, Name: "New"})
	if err != nil {
		t.Fatal(err)
	}
	second, err := svc.ResolveGenomeSelection(ctx, PathID(root), "two.fastq")
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := svc.Register(ctx, RegisterRequest{
		Version: first.Version, PersonID: first.PersonID, Root: PathID(root), Path: "two.fastq", FileVersion: second.FileVersion,
	})
	if err != nil || receipt.PersonID != first.PersonID {
		t.Fatalf("register into omitted destination: %+v, %v", receipt, err)
	}
	data, err := os.ReadFile(filepath.Join(root, "New", GenomeConfigFileName))
	if err != nil || !strings.Contains(string(data), "one.fastq") || !strings.Contains(string(data), "two.fastq") {
		t.Fatalf("expected both files in one catalog: %q, %v", data, err)
	}
}

func TestRegisterVisibilityOriginPrimaryMoveAndFactOverrides(t *testing.T) {
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, false)

	// Place a loose BAM and a loose VCF in a container folder so we can browse + register.
	inbox := filepath.Join(allowedRoot, "incoming")
	bamPath := filepath.Join(inbox, "sample.bam")
	vcfPath := filepath.Join(inbox, "sample.vcf.gz")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, vcfPath, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))

	// Browse root list -> browse incoming -> get file_version.
	rootsListing, err := svc.Browse(ctx, "", "", false)
	if err != nil {
		t.Fatalf("Browse roots: %v", err)
	}
	if len(rootsListing.Entries) != 1 || rootsListing.Entries[0].Kind != "directory" {
		t.Fatalf("unexpected root listing: %+v", rootsListing)
	}
	rootID := rootsListing.Entries[0].Root

	inboxListing, err := svc.Browse(ctx, rootID, "incoming", false)
	if err != nil {
		t.Fatalf("Browse incoming: %v", err)
	}
	var bamEntry, vcfEntry *BrowseEntry
	for i := range inboxListing.Entries {
		e := &inboxListing.Entries[i]
		if e.Name == "sample.bam" {
			bamEntry = e
		}
		if e.Name == "sample.vcf.gz" {
			vcfEntry = e
		}
	}
	if bamEntry == nil || bamEntry.FileVersion == "" || vcfEntry == nil || vcfEntry.FileVersion == "" {
		t.Fatalf("expected BAM and VCF browse entries with file_version, got %+v", inboxListing.Entries)
	}

	snap0, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}

	// Register BAM to a new person "Bob Tester".
	regReq := RegisterRequest{
		Version:     snap0.Version,
		FileVersion: bamEntry.FileVersion,
		Root:        bamEntry.Root,
		Path:        bamEntry.Path,
		Name:        "Bob Tester",
	}
	regRes, err := svc.Register(ctx, regReq)
	if err != nil {
		t.Fatalf("Register BAM: %v", err)
	}
	if regRes.PersonID == "" || regRes.FileID != PathID(bamPath) || regRes.Version == "" {
		t.Fatalf("unexpected Register result: %+v", regRes)
	}

	// Idempotent replay with exact same request returns same receipt.
	replayRes, err := svc.Register(ctx, regReq)
	if err != nil {
		t.Fatalf("Register replay: %v", err)
	}
	if replayRes.PersonID != regRes.PersonID || replayRes.FileID != regRes.FileID || replayRes.Version != regRes.Version {
		t.Fatalf("replay mismatch: got %+v want %+v", replayRes, regRes)
	}

	// Register VCF to the same person.
	regVCF, err := svc.Register(ctx, RegisterRequest{
		Version:     regRes.Version,
		FileVersion: vcfEntry.FileVersion,
		Root:        vcfEntry.Root,
		Path:        vcfEntry.Path,
		PersonID:    regRes.PersonID,
	})
	if err != nil {
		t.Fatalf("Register VCF: %v", err)
	}

	// Toggle VCF origin -> generated. A second origin save holding the same
	// original version (a concurrent Lab mark) must lose without overwriting it.
	origRes, err := svc.SetFileOrigin(ctx, regVCF.FileID, regVCF.Version, OriginGenerated)
	if err != nil {
		t.Fatalf("SetFileOrigin: %v", err)
	}
	_, err = svc.SetFileOrigin(ctx, regVCF.FileID, regVCF.Version, OriginLab)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on stale origin save, got %v", err)
	}
	snapOrig, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if snapOrig.Version != origRes.Version {
		t.Fatalf("stale origin save changed library version: got %s want %s", snapOrig.Version, origRes.Version)
	}
	bob := findPerson(snapOrig, regRes.PersonID)
	if bob == nil || len(bob.Files) != 2 {
		t.Fatalf("expected Bob with 2 files, got %+v", bob)
	}
	var foundVCF *LibraryFile
	for i := range bob.Files {
		if bob.Files[i].ID == regVCF.FileID {
			foundVCF = &bob.Files[i]
		}
	}
	if foundVCF == nil || foundVCF.Origin != OriginGenerated {
		t.Fatalf("expected VCF origin=generated, got %+v", foundVCF)
	}

	// Set Primary on BAM.
	primRes, err := svc.SetPrimary(ctx, regRes.PersonID, SetPrimaryRequest{
		Version: origRes.Version,
		FileID:  regRes.FileID,
	})
	if err != nil {
		t.Fatalf("SetPrimary: %v", err)
	}

	// Write wgsextract.sample.toml sex override on BAM and verify scanner reads it immediately!
	factsRes, err := svc.SetFileFactOverrides(ctx, regRes.FileID, SetFileFactsRequest{
		Version: primRes.Version,
		Sex:     ptrString("Female"),
	})
	if err != nil {
		t.Fatalf("SetFileFactOverrides: %v", err)
	}
	snapFacts, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	bob = findPerson(snapFacts, regRes.PersonID)
	var foundBAM *LibraryFile
	for i := range bob.Files {
		if bob.Files[i].ID == regRes.FileID {
			foundBAM = &bob.Files[i]
		}
	}
	if foundBAM == nil || foundBAM.Sex != "Female" || foundBAM.SexEvidence == nil || !foundBAM.SexEvidence.Declared {
		t.Fatalf("expected declared Female sex override from wgsextract.sample.toml, got %+v", foundBAM)
	}

	// Unlist VCF -> disappears from Bob, appears in Unlisted.
	visHide, err := svc.SetVisibility(ctx, regVCF.FileID, factsRes.Version, true, false)
	if err != nil {
		t.Fatalf("SetVisibility hide: %v", err)
	}
	snapHidden, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(snapHidden.Unlisted) != 1 || snapHidden.Unlisted[0].ID != regVCF.FileID {
		t.Fatalf("expected VCF in unlisted, got %+v", snapHidden.Unlisted)
	}

	// Restore VCF -> back in Bob.
	visRestore, err := svc.SetVisibility(ctx, regVCF.FileID, visHide.Version, true, true)
	if err != nil {
		t.Fatalf("SetVisibility restore: %v", err)
	}

	// Move VCF to a newly named person "Carol".
	moved, err := svc.MoveFilePerson(ctx, regVCF.FileID, MoveFilePersonRequest{
		Version: visRestore.Version,
		Name:    "Carol",
	})
	if err != nil {
		t.Fatalf("MoveFilePerson: %v", err)
	}
	snapMoved, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	carol := findPerson(snapMoved, moved.PersonID)
	if carol == nil || carol.Name != "Carol" || len(carol.Files) != 1 || carol.Files[0].ID != regVCF.FileID {
		t.Fatalf("expected Carol owning VCF, got %+v", carol)
	}
}

func TestDirectVerifiedOutputDeletionProtectsLabFilesAndUnlinksGeneratedWithSidecar(t *testing.T) {
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, true, true)

	aliceDir := filepath.Join(allowedRoot, "Alice")
	labBAM := filepath.Join(aliceDir, "original.bam")
	labBAI := labBAM + ".bai"
	genVCF := filepath.Join(aliceDir, "wgse", "alice_called.vcf.gz")
	genTBI := genVCF + ".tbi"

	writeFile(t, labBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, labBAI, []byte("BAI\x01"))
	writeFile(t, genVCF, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	writeFile(t, genTBI, []byte("TBI\x01"))

	cfgTOML := `
[entry]
name = "Alice"
kind = "genome"

[[files]]
path = "original.bam"
role = "alignment"
origin = "lab"

[[files]]
path = "wgse/alice_called.vcf.gz"
role = "vcf"
origin = "generated"
`
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte(cfgTOML))

	snap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	aliceID := PathID(aliceDir)
	labID := PathID(labBAM)
	genID := PathID(genVCF)

	// 1. Refusing lab original MUST return 403 lab_file_protected and leave BOTH files untouched!
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   snap.Version,
		Confirmed: true,
		FileIDs:   []string{genID, labID},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "lab_file_protected" {
		t.Fatalf("expected 403 lab_file_protected, got %v", err)
	}
	if _, serr := os.Stat(genVCF); serr != nil {
		t.Fatalf("generated file was deleted despite lab_file_protected abort: %v", serr)
	}
	if _, serr := os.Stat(labBAM); serr != nil {
		t.Fatalf("lab file missing: %v", serr)
	}

	// 2. Stale explicit file_stamp MUST return 409 library_changed.
	_, err = svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:    snap.Version,
		Confirmed:  true,
		FileIDs:    []string{genID},
		FileStamps: map[string][5]int64{genID: {1, 2, 3, 4, 5}},
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 409 || ae.Code != "library_changed" {
		t.Fatalf("expected 409 library_changed on stale file_stamp, got %v", err)
	}

	// 3. Preview removable outputs lists ONLY generated VCF + its .tbi (never lab BAM).
	preview, err := svc.PreviewRemovableOutputs(ctx, aliceID)
	if err != nil {
		t.Fatalf("PreviewRemovableOutputs: %v", err)
	}
	if !preview.DestructiveAllowed || len(preview.Files) != 1 || preview.Files[0].ID != genID || len(preview.Files[0].Indexes) != 1 || preview.Files[0].Indexes[0] != genTBI {
		t.Fatalf("unexpected removable preview: %+v", preview)
	}

	// 4. Direct verified output deletion with reviewed preview token unlinks generated VCF + .tbi with NO quarantine directory!
	delRes, err := svc.DeleteOutputs(ctx, DeleteOutputsRequest{
		Version:   preview.Version,
		Confirmed: true,
		PersonID:  aliceID,
		FileIDs:   []string{genID},
	})
	if err != nil {
		t.Fatalf("DeleteOutputs: %v", err)
	}
	if len(delRes.Deleted) != 2 {
		t.Fatalf("expected 2 deleted paths (vcf + tbi), got %+v", delRes.Deleted)
	}
	if _, serr := os.Stat(genVCF); !os.IsNotExist(serr) {
		t.Fatalf("expected genVCF removed, stat err=%v", serr)
	}
	if _, serr := os.Stat(genTBI); !os.IsNotExist(serr) {
		t.Fatalf("expected genTBI removed, stat err=%v", serr)
	}
	if _, serr := os.Stat(filepath.Join(filepath.Dir(genVCF), ".wgse-delete-quarantine")); !os.IsNotExist(serr) {
		t.Fatal("must NOT create .wgse-delete-quarantine staging directory (#2654)")
	}
	if _, serr := os.Stat(labBAM); serr != nil {
		t.Fatalf("lab BAM must remain intact: %v", serr)
	}

	// 5. Cache invalidated immediately: snapshot now shows only lab BAM.
	afterSnap, err := svc.Snapshot(ctx, SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatal(err)
	}
	if afterSnap.Version != delRes.Version {
		t.Fatalf("snapshot version %q != delete version %q", afterSnap.Version, delRes.Version)
	}
	alice := findPerson(afterSnap, aliceID)
	if alice == nil || len(alice.Files) != 1 || alice.Files[0].ID != labID {
		t.Fatalf("expected only lab BAM remaining, got %+v", alice)
	}
}

func TestStateDirInsideAllowedRootsRefusesEdits(t *testing.T) {
	ctx := context.Background()
	root := realTempDir(t)
	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(root, "state", "library.json"),
	})
	snap, err := svc.Snapshot(ctx, SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.CreatePerson(ctx, CreatePersonRequest{
		Version: snap.Version,
		Name:    "Should Fail",
	})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "library_read_only" {
		t.Fatalf("expected 403 library_read_only when state dir inside allowed root, got %v", err)
	}
}

func TestBrowseAndListDisks(t *testing.T) {
	ctx := context.Background()
	svc, allowedRoot, _, _ := newMutationTestFixture(t, false, false)

	sub := filepath.Join(allowedRoot, "folder_a")
	writeFile(t, filepath.Join(sub, "test.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n"))
	writeFile(t, filepath.Join(sub, "notes.txt"), []byte("not a genome"))
	writeFile(t, filepath.Join(sub, ".hidden.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

	// Root browse.
	rootList, err := svc.Browse(ctx, "", "", false)
	if err != nil {
		t.Fatal(err)
	}
	if len(rootList.Entries) != 1 {
		t.Fatalf("expected 1 root, got %+v", rootList)
	}
	rootID := rootList.Entries[0].Root

	// Traversal & invalid queries refused with 403 path_not_allowed.
	for _, bad := range []struct{ r, p string }{
		{"", "folder_a"},
		{"unknown-root", ""},
		{rootID, "../escape"},
		{rootID, ".hidden"},
	} {
		if _, err := svc.Browse(ctx, bad.r, bad.p, false); err == nil {
			t.Fatalf("expected error for browse(%q, %q)", bad.r, bad.p)
		} else if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
			t.Fatalf("browse(%q, %q): expected 403 path_not_allowed, got %v", bad.r, bad.p, err)
		}
	}

	// Genome-only browse returns only test.bam (hides notes.txt and .hidden.bam).
	gList, err := svc.Browse(ctx, rootID, "folder_a", false)
	if err != nil {
		t.Fatal(err)
	}
	if len(gList.Entries) != 1 || gList.Entries[0].Name != "test.bam" || gList.Entries[0].Kind != "BAM" || gList.Entries[0].FileVersion == "" {
		t.Fatalf("unexpected genome browse: %+v", gList.Entries)
	}

	// files=all browse returns both test.bam and notes.txt with size_bytes, still hiding dotfiles.
	allList, err := svc.Browse(ctx, rootID, "folder_a", true)
	if err != nil {
		t.Fatal(err)
	}
	if len(allList.Entries) != 2 {
		t.Fatalf("expected 2 entries with allFiles=true, got %+v", allList.Entries)
	}
	for _, e := range allList.Entries {
		if e.Kind != "file" || e.SizeBytes == nil {
			t.Fatalf("expected kind=file with size_bytes, got %+v", e)
		}
	}

	// ListDisks returns deduplicated local disk with valid free/total bytes and wire JSON shape.
	disks, err := svc.ListDisks(ctx, DiskReservation{KnownBytes: 0, UnestimatedJobs: 0})
	if err != nil {
		t.Fatalf("ListDisks: %v", err)
	}
	if len(disks.Disks) != 1 {
		t.Fatalf("expected 1 disk, got %+v", disks.Disks)
	}
	d := disks.Disks[0]
	if d.ID != PathID(allowedRoot) || d.TotalBytes <= 0 || d.FreeBytes < 0 || d.ReservedBytes == nil || *d.ReservedBytes != 0 {
		t.Fatalf("unexpected disk entry: %+v", d)
	}
	rawJSON, err := json.Marshal(disks)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(rawJSON), `"reserved_bytes":0`) {
		t.Fatalf("expected reserved_bytes:0 in JSON, got %s", string(rawJSON))
	}

	// Unestimated active job sets reserved_bytes to null.
	disksBusy, err := svc.ListDisks(ctx, DiskReservation{KnownBytes: 0, UnestimatedJobs: 1})
	if err != nil {
		t.Fatal(err)
	}
	rawBusy, _ := json.Marshal(disksBusy)
	if !strings.Contains(string(rawBusy), `"reserved_bytes":null`) {
		t.Fatalf("expected reserved_bytes:null when unestimated_jobs>0, got %s", string(rawBusy))
	}
}

func ptrString(s string) *string { return &s }

func TestDeletionPlanningAndAdmissionUsePolicyDeletableOrigin(t *testing.T) {
	if !isDeletableFileOrigin(OriginGenerated) {
		t.Fatalf("expected OriginGenerated to be deletable")
	}
	for _, blocked := range []Origin{"", OriginLab, Origin("unknown")} {
		if isDeletableFileOrigin(blocked) {
			t.Fatalf("origin %q must not be deletable", blocked)
		}
	}

	root := realTempDir(t)
	emptyOriginPath := filepath.Join(root, "empty-origin.vcf.gz")
	genPath := filepath.Join(root, "generated.vcf.gz")
	for _, p := range []string{emptyOriginPath, genPath} {
		if err := os.WriteFile(p, []byte("vcf-data"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	vfEmpty, err := VerifyRegularFileInRoots(emptyOriginPath, []string{root})
	if err != nil {
		t.Fatal(err)
	}
	vfGen, err := VerifyRegularFileInRoots(genPath, []string{root})
	if err != nil {
		t.Fatal(err)
	}
	files := []LibraryFile{
		{ID: "empty-id", Name: "empty-origin.vcf.gz", Origin: ""},
		{ID: "gen-id", Name: "generated.vcf.gz", Origin: OriginGenerated},
	}
	locs := map[string]string{
		"empty-id": vfEmpty.Path,
		"gen-id":   vfGen.Path,
	}
	stamps := map[string]FileStamp{
		"empty-id": vfEmpty.Stamp,
		"gen-id":   vfGen.Stamp,
	}

	items, _ := removableOutputsPlan(files, locs, stamps, []string{root}, nil, nil)
	if len(items) != 1 || items[0].ID != "gen-id" {
		t.Fatalf("expected only generated file in removableOutputsPlan, got %+v", items)
	}

	candidateMap := map[string]LibraryFile{
		"empty-id": files[0],
		"gen-id":   files[1],
	}
	_, err = deleteVerifiedOutputsLocked(UnlinkVerifiedFile, nil, []string{"empty-id"}, candidateMap, locs, stamps, []string{root}, nil, nil, true, false, nil, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != defaultLibraryPolicy.LabFileProtectedCode() {
		t.Fatalf("expected 403 %s for empty origin in deleteVerifiedOutputsLocked, got %v", defaultLibraryPolicy.LabFileProtectedCode(), err)
	}
}
