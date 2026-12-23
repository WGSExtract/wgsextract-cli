package library

import (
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
