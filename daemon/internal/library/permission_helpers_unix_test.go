//go:build !windows

package library

import (
	"os"
	"testing"
)

func denySavedFolderRead(t *testing.T, folder string) {
	t.Helper()
	if err := os.Chmod(folder, 0); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(folder, 0700) })
}

// Unix can list a directory without search permission.
func denyChildStat(t *testing.T, parent, child string) func() {
	t.Helper()
	if os.Geteuid() == 0 {
		t.Skip("root bypasses directory permissions")
	}
	if err := os.Chmod(parent, 0o644); err != nil {
		t.Fatal(err)
	}
	restore := func() {
		if err := os.Chmod(parent, 0o700); err != nil {
			t.Error(err)
		}
	}
	t.Cleanup(restore)
	return restore
}
