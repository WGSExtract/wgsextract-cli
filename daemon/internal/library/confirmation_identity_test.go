package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const (
	refsIDA = "18446744073709551623" // 1<<64|7
	refsIDB = "36893488147419103239" // 2<<64|7
)

// withFileID returns the stamp of another ReFS file that shares everything else.
func withFileID(s FileStamp, id string) FileStamp {
	s.Ino128, s.Ino128Unavailable = id, id == ""
	return s
}

// A replacement may share the confirmed file's 64-bit index, size and times. It
// was never confirmed, so it must stay (#2995).
func TestDeletionStopsWhenOnlyTheCompleteFileIDChanged(t *testing.T) {
	root := realTempDir(t)
	made := filepath.Join(root, "made.bam")
	index := made + ".bai"
	generated := map[string]LibraryFile{PathID(made): {ID: PathID(made), Name: "made.bam", Origin: OriginGenerated}}
	setup := func() (VerifiedFile, VerifiedFile) {
		t.Helper()
		writeFile(t, made, []byte("replacement"))
		writeFile(t, index, []byte("replacement index"))
		file, err := VerifyRegularFileInRoots(made, []string{root})
		if err != nil {
			t.Fatal(err)
		}
		sidecar, err := VerifyRegularFileInRoots(index, []string{root})
		if err != nil {
			t.Fatal(err)
		}
		return file, sidecar
	}
	remove := func(confirmed, confirmedIndex FileStamp) error {
		_, err := deleteVerifiedOutputsLocked(
			[]string{PathID(made)}, generated,
			map[string]string{PathID(made): made}, map[string]FileStamp{PathID(made): confirmed},
			[]string{root}, nil, nil, true, true,
			map[string][]sidecarStamp{PathID(made): {{Path: index, Stamp: confirmedIndex}}}, nil, nil,
		)
		return err
	}
	unlink := func(expected FileStamp) error {
		return UnlinkVerifiedFile(VerifiedFile{Path: made}, []string{root}, &expected)
	}
	for name, run := range map[string]func(file, sidecar FileStamp) error{
		"replaced output":                 func(f, s FileStamp) error { return remove(withFileID(f, refsIDB), s) },
		"replaced index":                  func(f, s FileStamp) error { return remove(f, withFileID(s, refsIDB)) },
		"output replaced before unlink":   func(f, _ FileStamp) error { return unlink(withFileID(f, refsIDB)) },
		"confirmed without a complete ID": func(f, _ FileStamp) error { return unlink(withFileID(f, "")) },
	} {
		file, sidecar := setup()
		if ae, ok := AsAPIError(run(file.Stamp, sidecar.Stamp)); !ok || ae.Code != "library_changed" {
			t.Errorf("%s: err = %v, want library_changed", name, ae)
		}
		for _, path := range []string{made, index} {
			if _, err := os.Stat(path); err != nil {
				t.Errorf("%s: %s was deleted", name, filepath.Base(path))
			}
		}
	}
	file, sidecar := setup()
	if err := remove(file.Stamp, sidecar.Stamp); err != nil {
		t.Errorf("the confirmed files were not deleted: %v", err)
	}
}

// Settings written since they were read must not be overwritten.
func TestWorkspaceWriteStopsWhenOnlyTheCompleteFileIDChanged(t *testing.T) {
	folder := realTempDir(t)
	path := filepath.Join(folder, WorkspaceFileName)
	writeFile(t, path, []byte("schema = \"wgsextract.sample/1\"\n"))
	file, err := VerifyRegularFileInRoots(path, []string{folder})
	if err != nil {
		t.Fatal(err)
	}
	read := withFileID(file.Stamp, refsIDB)
	err = WriteSampleWorkspaceOverrideConfined(context.Background(), folder, filepath.Join(folder, "a.bam"), true,
		map[string]string{"sex": "Male"}, &read, nil)
	if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
		t.Errorf("err = %v, want library_changed", err)
	}
}

func TestVersionsNameTheCompleteFileID(t *testing.T) {
	refs := FileStamp{Dev: 1, Ino: 7, Ino128: refsIDA, Size: 3, MtimeNs: 4, CtimeNs: 5}
	ntfs := FileStamp{Dev: 9223372036854775813, Ino: 9223372036854775809, Size: 3, MtimeNs: 4, CtimeNs: 5}
	meta := func(s FileStamp) confined.FileMeta {
		return confined.FileMeta{Dev: s.Dev, Ino: s.Ino, Ino128: s.Ino128, Size: s.Size, MtimeNs: s.MtimeNs, CtimeNs: s.CtimeNs}
	}
	digest := func(text string) string {
		sum := sha256.Sum256([]byte(text))
		return hex.EncodeToString(sum[:])
	}
	// The text that earlier versions hashed for files without a 128-bit ID.
	const signed = "-9223372036854775803,-9223372036854775807,3,4,5"
	for name, tc := range map[string]struct {
		version func(FileStamp) string
		legacy  string
	}{
		"deletion confirmation": {func(s FileStamp) string {
			return computeRemovableOutputsVersion("v", "p", map[string][]sidecarStamp{"f": {{Path: "i", Stamp: s}}})
		}, digest(`["removable-outputs","v","p",{"f":[["i",[` + signed + `]]]}]`)},
		"file generation": {func(s FileStamp) string { return FileGeneration("f", s) }, digest(`["f",[` + signed + `]]`)},
		"file version": {func(s FileStamp) string { return ComputeFileVersion("f", s, "fp") },
			digest("f:(-9223372036854775803, -9223372036854775807, 3, 4, 5):fp")},
		"photo ETag": {func(s FileStamp) string { return PhotoETag(meta(s)) },
			digest(fmt.Sprintf("(%d, %d, 3, 4, 5)", ntfs.Dev, ntfs.Ino))[:32]},
	} {
		if tc.version(refs) == tc.version(withFileID(refs, refsIDB)) {
			t.Errorf("%s: two ReFS files sharing a 64-bit index have one version", name)
		}
		if got := tc.version(ntfs); got != tc.legacy {
			t.Errorf("%s: NTFS version changed to %s, want %s", name, got, tc.legacy)
		}
	}
	if sameDirStamp(refs, withFileID(refs, refsIDB)) || !sameDirStamp(refs, refs) || !sameDirStamp(ntfs, ntfs) {
		t.Error("a cached folder listing must be reused for the same folder only")
	}
}
