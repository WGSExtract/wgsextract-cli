package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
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
// was never confirmed, so it must stay (#3220).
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
		_, err := deleteVerifiedOutputsLocked(UnlinkVerifiedFile, nil,
			[]string{PathID(made)}, generated,
			map[string]string{PathID(made): made}, map[string]FileStamp{PathID(made): confirmed},
			[]string{root}, nil, nil, true, true,
			map[string][]sidecarStamp{PathID(made): {{Path: index, Stamp: confirmedIndex}}}, nil,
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

func TestRemovalVersionIncludesCompleteIdentity(t *testing.T) {
	version := func(s FileStamp) string {
		return computeRemovableOutputsVersion("v", "p", map[string][]sidecarStamp{"f": {{Path: "i", Stamp: s}}})
	}
	refs := FileStamp{Dev: 1, Ino: 7, Ino128: refsIDA, Size: 3, MtimeNs: 4, CtimeNs: 5}
	if version(refs) == version(withFileID(refs, refsIDB)) {
		t.Error("confirmation accepts a different full ID")
	}
	ntfs := FileStamp{Dev: 9223372036854775813, Ino: 9223372036854775809, Size: 3, MtimeNs: 4, CtimeNs: 5}
	sum := sha256.Sum256([]byte(`["removable-outputs","v","p",{"f":[["i",[-9223372036854775803,-9223372036854775807,3,4,5]]]}]`))
	if version(ntfs) != hex.EncodeToString(sum[:]) {
		t.Error("legacy signed confirmation changed")
	}
}

func TestRegistryWriteStopsWhenOnlyTheCompleteFileIDChanged(t *testing.T) {
	folder := realTempDir(t)
	path := filepath.Join(folder, "library.json")
	writeFile(t, path, []byte(`{"revision":"before"}`))
	file, err := VerifyRegularFileInRoots(path, []string{folder})
	if err != nil {
		t.Fatal(err)
	}
	read := withFileID(file.Stamp, refsIDB)
	_, err = WriteRegistryFileConfined(context.Background(), path, &RegistryFile{Revision: "after"}, &read, "before", nil)
	if ae, ok := AsAPIError(err); !ok || ae.Code != "library_changed" {
		t.Errorf("err = %v, want library_changed", err)
	}
}

// The Library version confirms which outputs may be deleted, so a replacement
// that shares a 64-bit index must change it (#3220).
func TestLibraryVersionNamesTheCompleteFileID(t *testing.T) {
	version := func(s FileStamp) string {
		return computePythonLibraryVersion("", "r", &Library{}, map[string]FileStamp{"f": s})
	}
	refs := FileStamp{Dev: 1, Ino: 7, Ino128: refsIDA, Size: 3, MtimeNs: 4, CtimeNs: 5}
	if version(refs) == version(withFileID(refs, refsIDB)) {
		t.Error("two ReFS files sharing a 64-bit index have one Library version")
	}
	sum := sha256.Sum256([]byte(`["` + PathID("") + `","r",{"people":[],"truncated":false,"unassigned":[],"unlisted":[],"version":""},{"f":[1,-9223372036854775807,3,4,5]}]`))
	if got, want := version(FileStamp{Dev: 1, Ino: 9223372036854775809, Size: 3, MtimeNs: 4, CtimeNs: 5}), hex.EncodeToString(sum[:]); got != want {
		t.Errorf("NTFS Library version changed to %s, want %s", got, want)
	}
}

func TestRemovalExplicitLegacyGuardNeedsCompleteIdentity(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, "made.bam")
	writeFile(t, path, []byte("made"))
	verified, err := VerifyRegularFileInRoots(path, []string{root})
	if err != nil {
		t.Fatal(err)
	}
	id := PathID(path)
	remove := func(st FileStamp, explicit map[string][5]int64) error {
		_, err := deleteVerifiedOutputsLocked(UnlinkVerifiedFile, nil, []string{id}, map[string]LibraryFile{id: {ID: id, Name: "made.bam", Origin: OriginGenerated}}, map[string]string{id: path}, map[string]FileStamp{id: st}, []string{root}, nil, nil, true, false, nil, explicit)
		return err
	}
	legacy := verified.Stamp
	legacy.Ino128 = ""
	explicit := map[string][5]int64{id: legacy.PythonTuple()}
	if verified.Stamp.Ino128 != "" {
		for _, st := range []FileStamp{legacy, verified.Stamp} {
			if ae, ok := AsAPIError(remove(st, explicit)); !ok || ae.Code != "library_changed" {
				t.Fatalf("accepted legacy ReFS guard: %v", ae)
			}
			if _, err := os.Stat(path); err != nil {
				t.Fatal(err)
			}
		}
		// A new review carries the full identity in its version instead.
		explicit = nil
	}
	if err := remove(verified.Stamp, explicit); err != nil {
		t.Fatal(err)
	}
}

func TestRemovalStampRoundTripAndRescan(t *testing.T) {
	for _, stamp := range []FileStamp{mainNTFSStamp(), {Dev: 42, Ino: 1<<53 + 7, MtimeNs: 3, CtimeNs: 4}} {
		data, err := json.Marshal(stamp)
		if err != nil {
			t.Fatal(err)
		}
		var loaded FileStamp
		if err := json.Unmarshal(data, &loaded); err != nil || !loaded.sameGeneration(stamp) {
			t.Fatalf("legacy round trip %s: %v", data, err)
		}
		live := withFileID(stamp, refsIDA)
		if loaded.sameGeneration(live) || live.sameGeneration(loaded) {
			t.Fatal("upgraded a legacy index without independent proof")
		}
		scanned, err := json.Marshal(live)
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(scanned, &loaded); err != nil {
			t.Fatal(err)
		}
		// When both records carry independent full IDs the old index no longer matters.
		live.Ino++
		if !loaded.sameGeneration(live) || loaded.sameGeneration(withFileID(live, refsIDB)) {
			t.Fatal("full-ID proof lost on safe save")
		}
	}
}
