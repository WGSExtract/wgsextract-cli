//go:build windows

package confined

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

func hintDirectoryLink(t *testing.T, name, target string) {
	t.Helper()
	namePtr, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		t.Fatal(err)
	}
	targetPtr, err := syscall.UTF16PtrFromString(target)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.CreateSymbolicLink(namePtr, targetPtr, 1); err != nil {
		t.Skipf("directory symlink creation unavailable: %v", err)
	}
}

func TestRootLinkHintPinnedParentIgnoresPathSwap(t *testing.T) {
	root := t.TempDir()
	parentPath := filepath.Join(root, "parent")
	replacement := filepath.Join(root, "replacement")
	safe := filepath.Join(root, "safe space-é")
	other := filepath.Join(root, "other")
	for _, dir := range []string{parentPath, replacement, safe, other} {
		if err := os.Mkdir(dir, 0700); err != nil {
			t.Fatal(err)
		}
	}
	hintDirectoryLink(t, filepath.Join(parentPath, "child"), safe)
	hintDirectoryLink(t, filepath.Join(replacement, "child"), other)
	parent, err := OpenDirNoFollow(parentPath)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	if err := os.Rename(parentPath, filepath.Join(root, "moved")); err != nil {
		t.Fatal(err)
	}
	hintDirectoryLink(t, parentPath, replacement)
	link, target := rootLinkHintFromDir(parent, parentPath, []string{"child", "bundle"})
	if link != filepath.Join(parentPath, "child") || target != filepath.Join(safe, "bundle") {
		t.Fatalf("pinned hint = %q, %q", link, target)
	}
	// A new walk sees the replacement link; the pinned walk above must not.
	link, target = RootLinkHint(filepath.Join(parentPath, "child", "bundle"))
	if link != parentPath || target != filepath.Join(replacement, "child", "bundle") {
		t.Fatalf("new hint = %q, %q", link, target)
	}
}
