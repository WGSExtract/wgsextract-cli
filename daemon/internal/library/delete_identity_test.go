package library

import (
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// A shared index is removed only with its last owner. ReFS may give an unrelated
// file the same 64-bit index as one being deleted, which must not count (#2995).
func TestSharedIndexKeepsAnOwnerThatOnlySharesA64BitIndex(t *testing.T) {
	const fullA, fullB = "18446744073709551623", "36893488147419103239" // 1<<64|7, 2<<64|7
	dir := t.TempDir()
	index := VerifiedFile{
		Path: filepath.Join(dir, "kit.bai"), Root: dir, Parts: []string{"kit.bai"},
		Stamp: FileStamp{Dev: 1, Ino: 9},
	}
	for name, tc := range map[string]struct {
		deleting, owner FileStamp
		kept            bool
	}{
		"another ReFS file with the same index": {FileStamp{Dev: 1, Ino: 7, Ino128: fullA}, FileStamp{Dev: 1, Ino: 7, Ino128: fullB}, true},
		"an owner without a complete ID":        {FileStamp{Dev: 1, Ino: 7}, FileStamp{Dev: 1, Ino: 7, Ino128Unavailable: true}, true},
		"a link to the deleted ReFS file":       {FileStamp{Dev: 1, Ino: 7, Ino128: fullA}, FileStamp{Dev: 1, Ino: 7, Ino128: fullA}, false},
		"a link to the deleted NTFS file":       {FileStamp{Dev: 1, Ino: 9223372036854775809}, FileStamp{Dev: 1, Ino: 9223372036854775809}, false},
	} {
		deletingIDs := map[confined.ObjectID]struct{}{}
		if id, ok := fileIdentityFromStamp(tc.deleting).complete(); ok {
			deletingIDs[id] = struct{}{}
		}
		owner := diskOwnerRef{key: PathKey(filepath.Join(dir, "other.bam"))}
		owner.id, owner.hasID = fileIdentityFromStamp(tc.owner).complete()
		cache := dirOwnerCache{dir: {PathKey(index.Path): {owner}}}
		if got := hasOtherDiskOwner(index, nil, deletingIDs, cache); got != tc.kept {
			t.Errorf("%s: index kept = %v, want %v", name, got, tc.kept)
		}
	}
}
