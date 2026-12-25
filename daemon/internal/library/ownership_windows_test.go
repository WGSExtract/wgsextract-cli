package library

import (
	"os"
	"path/filepath"
	"testing"
)

func TestOwnershipReadOnlyFolderAttribute(t *testing.T) {
	for _, op := range []string{"move", "register"} {
		t.Run(op, func(t *testing.T) {
			opts, root, src, dst := ownershipFixture(t, true)
			// On Windows Chmod sets FILE_ATTRIBUTE_READONLY, not a directory ACL.
			dir := filepath.Dir(src)
			if err := os.Chmod(dir, 0o555); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(dir, 0o755) })
			svc := NewService(opts)
			defer svc.Close()
			if err := ownershipEdit(t, t.Context(), svc, op, root, PathID(filepath.Dir(dst))); err != nil {
				t.Fatal(err)
			}
		})
	}
}
