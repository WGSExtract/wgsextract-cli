package library

import (
	"crypto/sha256"
	"encoding/hex"
	"testing"
)

// The Library version confirms which outputs may be deleted, so a replacement
// that shares a 64-bit index must change it (#2995).
func TestLibraryVersionNamesTheCompleteFileID(t *testing.T) {
	version := func(s FileStamp) string {
		return computePythonLibraryVersion("", "r", &Library{}, map[string]stampTuple{"f": s.versionTuple()})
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
