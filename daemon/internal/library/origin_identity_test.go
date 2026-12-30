package library

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
)

// ReFS may give an unrelated lab original the 64-bit index of a generated file.
// Taking its "generated" origin would let the original be deleted (#2995).
func TestGeneratedOriginNeedsTheCompleteFileID(t *testing.T) {
	root := realTempDir(t)
	folder := filepath.Join(root, "Alice")
	made, lab := filepath.Join(folder, "made.bam"), filepath.Join(root, "original.bam")
	writeFile(t, made, []byte("made by a job"))
	writeFile(t, lab, []byte("from the lab"))
	madeFile, err := VerifyRegularFileInRoots(made, []string{root})
	if err != nil {
		t.Fatal(err)
	}
	otherID := func(s FileStamp) FileStamp {
		s.Ino128 = "36893488147419103239" // 2<<64|7
		return s
	}
	unknownID := func(s FileStamp) FileStamp {
		s.Ino128, s.Ino128Unavailable = "", true
		return s
	}
	origin := func(catalogued Origin, stamp FileStamp) Origin {
		overlays := []*MyGenomesEntry{{Folder: folder, Files: []CatalogFileRecord{{Path: made, Origin: catalogued}}}}
		return EffectiveOriginWithIdentity(PathID(lab), lab, fileIdentityFromStamp(stamp), nil, overlays,
			buildCatalogProtectionIndex(overlays, []string{root}))
	}
	for name, tc := range map[string]struct {
		catalogued Origin
		stamp      FileStamp
		want       Origin
	}{
		"a lab file with the generated file's 64-bit index": {OriginGenerated, otherID(madeFile.Stamp), OriginLab},
		"a file whose complete ID can't be read":            {OriginGenerated, unknownID(madeFile.Stamp), OriginLab},
		"another name for the generated file":               {OriginGenerated, madeFile.Stamp, OriginGenerated},
		"another name for a lab file":                       {OriginLab, madeFile.Stamp, OriginLab},
		"a file with a lab file's 64-bit index":             {OriginLab, otherID(madeFile.Stamp), OriginLab},
	} {
		if got := origin(tc.catalogued, tc.stamp); got != tc.want {
			t.Errorf("%s: origin %q, want %q", name, got, tc.want)
		}
	}
}

// Another file that could own an index keeps it unless its complete ID proves
// it's being deleted too. ReFS may repeat a 64-bit index (#2995).
func TestSharedIndexIsKeptForAFileWithTheSame64BitID(t *testing.T) {
	const reusedIndex = "36893488147419103239" // 2<<64|7
	for name, tc := range map[string]struct {
		stamp       func(*FileStamp)
		wantDeleted bool
	}{
		"another file with the same 64-bit index": {func(s *FileStamp) { s.Ino128 = reusedIndex }, false},
		"a file whose complete ID can't be read":  {func(s *FileStamp) { s.Ino128, s.Ino128Unavailable = "", true }, false},
		"another name for the deleted file":       {func(*FileStamp) {}, true},
	} {
		t.Run(name, func(t *testing.T) {
			root := realTempDir(t)
			bam, bcf, csi := filepath.Join(root, "sample.bam"), filepath.Join(root, "sample.bcf"), filepath.Join(root, "sample.csi")
			writeFile(t, bam, []byte("made by a job"))
			writeFile(t, csi, []byte("index"))
			// A hard link gives both files one 64-bit index; the stamp then decides
			// whether their complete IDs differ.
			if err := os.Link(bam, bcf); err != nil {
				t.Fatal(err)
			}
			verified, err := VerifyRegularFileInRoots(bam, []string{root})
			if err != nil {
				t.Fatal(err)
			}
			stamp := verified.Stamp
			tc.stamp(&stamp)
			file := LibraryFile{ID: "bam", Name: "sample.bam", Origin: OriginGenerated}
			locations, stamps := map[string]string{"bam": bam}, map[string]FileStamp{"bam": stamp}

			items, _ := removableOutputsPlan([]LibraryFile{file}, locations, stamps, []string{root}, nil, nil)
			if len(items) != 1 || (len(items[0].Indexes) == 1) != tc.wantDeleted {
				t.Errorf("plan %+v, want the index in it: %v", items, tc.wantDeleted)
			}
			if _, err := deleteVerifiedOutputsLocked(UnlinkVerifiedFile, nil, []string{"bam"}, map[string]LibraryFile{"bam": file},
				locations, stamps, []string{root}, nil, nil, true, true, nil, nil); !tc.wantDeleted {
				if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
					t.Fatalf("incomplete or different output identity: %v", err)
				}
				if _, err := os.Stat(bam); err != nil {
					t.Fatalf("unconfirmed output removed: %v", err)
				}
			} else if err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(csi); errors.Is(err, os.ErrNotExist) != tc.wantDeleted {
				t.Errorf("index after deletion: %v, want deleted: %v", err, tc.wantDeleted)
			}
		})
	}
}

func TestIndexWithAnOwners64BitIDStillHasAnOwner(t *testing.T) {
	root := realTempDir(t)
	bcf, csi := filepath.Join(root, "sample.bcf"), filepath.Join(root, "sample.csi")
	writeFile(t, bcf, []byte("variants"))
	if err := os.Link(bcf, csi); err != nil {
		t.Fatal(err)
	}
	index, err := VerifyRegularFileInRoots(csi, []string{root})
	if err != nil {
		t.Fatal(err)
	}
	index.Stamp.Ino128 = "36893488147419103239" // 2<<64|7
	if !hasOtherDiskOwner(index, nil, nil, make(dirOwnerCache)) {
		t.Error("the index's owner was mistaken for the index itself")
	}
}
