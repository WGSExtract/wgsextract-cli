//go:build !windows

package confined

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRootLinkHint(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink("../target", link); err != nil {
		t.Fatal(err)
	}
	got, target := RootLinkHint(filepath.Join(link, "child"))
	if got != link || target != filepath.Join(filepath.Dir(base), "target", "child") {
		t.Fatalf("got %q %q", got, target)
	}
}

func TestRootLinkHintPinsParentsDuringReplacement(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	parent := filepath.Join(base, "parent")
	outside := filepath.Join(base, "outside")
	for _, dir := range []string{parent, outside} {
		if err := os.Mkdir(dir, 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("original", filepath.Join(parent, "link")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("wrong", filepath.Join(outside, "link")); err != nil {
		t.Fatal(err)
	}
	stat := func(fd *os.File, name string) (FileMeta, error) {
		if name == "link" {
			if err := os.Rename(parent, parent+"-old"); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(outside, parent); err != nil {
				t.Fatal(err)
			}
		}
		return StatChildNoFollow(fd, name)
	}
	link, target := rootLinkHint(filepath.Join(parent, "link"), stat)
	if link != filepath.Join(parent, "link") || target != filepath.Join(parent, "original") {
		t.Fatalf("followed swapped ancestor: %q %q", link, target)
	}
}
