package classic

import (
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// ReFS may give two files the same 64-bit index; only the full ID tells them apart (#2995).
func TestCountMetaSizeUsesTheCompleteFileID(t *testing.T) {
	file := func(ino uint64, full string) confined.FileMeta {
		return confined.FileMeta{Dev: 1, Ino: ino, Ino128: full, Nlink: 2, Size: 10, IsRegular: true}
	}
	for name, tc := range map[string]struct {
		files []confined.FileMeta
		want  int64
	}{
		"links to one ReFS file":          {[]confined.FileMeta{file(7, "18446744073709551623"), file(7, "18446744073709551623")}, 10},
		"two ReFS files sharing an index": {[]confined.FileMeta{file(7, "18446744073709551623"), file(7, "36893488147419103239")}, 20},
		"links to one NTFS or POSIX file": {[]confined.FileMeta{file(9223372036854775809, ""), file(9223372036854775809, "")}, 10},
		"two NTFS or POSIX files":         {[]confined.FileMeta{file(7, ""), file(8, "")}, 20},
	} {
		seen := map[string]struct{}{}
		var total int64
		for _, meta := range tc.files {
			total += countMetaSize(meta, seen)
		}
		if total != tc.want {
			t.Errorf("%s: counted %d bytes, want %d", name, total, tc.want)
		}
	}
}

// Exercise the strict bridge's counting seam, including IDs which no fixture
// filesystem can be asked to allocate on demand.
func TestCountBridgeMetaSizeFullIDs(t *testing.T) {
	seen := map[string]struct{}{}
	for _, id := range []string{"18446744073709551623", "36893488147419103239", "18446744073709551623"} {
		meta := confined.FileMeta{Dev: 1, Ino: 7, Ino128: id, Nlink: 2, Size: 10, IsRegular: true}
		want := int64(10)
		if len(seen) == 2 {
			want = 0
		}
		got, err := countBridgeMetaSize(meta, seen, true)
		if err != nil || got != want {
			t.Fatalf("ID %s: got %d, %v; want %d", id, got, err, want)
		}
	}
	meta := confined.FileMeta{Dev: 1, Ino: 7, Ino128Unavailable: true, Nlink: 2, Size: 10, IsRegular: true}
	if _, err := countBridgeMetaSize(meta, seen, true); err != confined.ErrUnknownIdentity {
		t.Fatalf("unknown full ID: %v", err)
	}
	if len(seen) != 2 {
		t.Fatal("failed query changed identities")
	}
}
