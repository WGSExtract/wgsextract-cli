package library

import (
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// The cache folder isn't a protected genome folder just because ReFS gave both
// the same 64-bit index. Refusing it would rescan the whole library at each start (#2995).
func TestProtectedRootCheckNeedsTheCompleteFolderID(t *testing.T) {
	root := realTempDir(t)
	dir, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	cacheMeta, err := confined.FileHandleMeta(dir)
	if err != nil {
		t.Fatal(err)
	}
	collision, unreadable := cacheMeta, cacheMeta
	collision.Ino128 = "36893488147419103239"
	unreadable.Ino128, unreadable.Ino128Unavailable = "", true
	elsewhere := filepath.Join(filepath.Dir(root), "genomes")
	for name, tc := range map[string]struct {
		folder  confined.FileMeta
		blocked bool
	}{
		"the protected folder itself":     {cacheMeta, true},
		"a folder sharing the index":      {collision, false},
		"a folder whose ID can't be read": {unreadable, true},
	} {
		existing := []protectedRootSpec{{existing: &tc.folder, canonicalPath: elsewhere}}
		if got := handleMatchesAnySpec(dir, root, existing); got != tc.blocked {
			t.Errorf("%s: open folder blocked = %v, want %v", name, got, tc.blocked)
		}
		if got := prospectiveChildBlocked(dir, root, "cache", existing); got != tc.blocked {
			t.Errorf("%s: new folder blocked = %v, want %v", name, got, tc.blocked)
		}
		pending := []protectedRootSpec{{ancestor: &tc.folder, pendingSegments: []string{"cache"}, canonicalPath: elsewhere}}
		if got := prospectiveChildBlocked(dir, root, "cache", pending); got != tc.blocked {
			t.Errorf("%s: planned protected folder blocked = %v, want %v", name, got, tc.blocked)
		}
	}
}
