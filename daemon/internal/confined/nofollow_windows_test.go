//go:build windows

package confined

import (
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func TestOpenDirNoFollowReadDirAndMetaWindows(t *testing.T) {
	root := t.TempDir()
	personDir := filepath.Join(root, "Alice")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	samplePath := filepath.Join(personDir, "alice.cfa")
	const wantContent = ">chr1\nACGT\n"
	if err := os.WriteFile(samplePath, []byte(wantContent), 0o644); err != nil {
		t.Fatalf("write sample: %v", err)
	}

	rootFD, err := OpenDirNoFollow(root)
	if err != nil {
		t.Fatalf("OpenDirNoFollow(%q): %v", root, err)
	}
	defer rootFD.Close()

	rootMeta, err := FileHandleMeta(rootFD)
	if err != nil {
		t.Fatalf("FileHandleMeta(rootFD): %v", err)
	}
	if !rootMeta.IsDir || rootMeta.IsSymlink {
		t.Fatalf("unexpected rootMeta: %+v", rootMeta)
	}

	entries, err := rootFD.ReadDir(-1)
	if err != nil {
		t.Fatalf("rootFD.ReadDir: %v", err)
	}
	if len(entries) != 1 || entries[0].Name() != "Alice" {
		t.Fatalf("unexpected root entries: %v", entries)
	}

	childFD, err := OpenChildDirNoFollow(rootFD, "Alice")
	if err != nil {
		t.Fatalf("OpenChildDirNoFollow(Alice): %v", err)
	}
	defer childFD.Close()

	childMeta, err := FileHandleMeta(childFD)
	if err != nil {
		t.Fatalf("FileHandleMeta(childFD): %v", err)
	}
	if !childMeta.IsDir || childMeta.IsSymlink {
		t.Fatalf("unexpected childMeta: %+v", childMeta)
	}

	fileMeta, err := StatChildNoFollow(childFD, "alice.cfa")
	if err != nil {
		t.Fatalf("StatChildNoFollow(alice.cfa): %v", err)
	}
	if !fileMeta.IsRegular || fileMeta.IsDir || fileMeta.IsSymlink {
		t.Fatalf("unexpected fileMeta: %+v", fileMeta)
	}

	f, err := OpenChildFileNoFollow(childFD, "alice.cfa", false)
	if err != nil {
		t.Fatalf("OpenChildFileNoFollow(alice.cfa): %v", err)
	}
	defer f.Close()

	got, err := io.ReadAll(f)
	if err != nil {
		t.Fatalf("ReadAll: %v", err)
	}
	if string(got) != wantContent {
		t.Fatalf("content = %q, want %q", string(got), wantContent)
	}
}

func TestOpenDirNoFollowRefusesJunctionWindows(t *testing.T) {
	root := t.TempDir()
	target := filepath.Join(root, "target")
	if err := os.MkdirAll(filepath.Join(target, "child"), 0o755); err != nil {
		t.Fatal(err)
	}
	junction := filepath.Join(root, "junction")
	if out, err := exec.Command("cmd", "/c", "mklink", "/J", junction, target).CombinedOutput(); err != nil {
		t.Fatalf("mklink: %v: %s", err, out)
	}
	dir, err := OpenDirNoFollow(filepath.Join(target, "child"))
	if err != nil {
		t.Fatalf("ordinary folder: %v", err)
	}
	_ = dir.Close()
	for _, path := range []string{junction, filepath.Join(junction, "child")} {
		dir, err := OpenDirNoFollow(path)
		if err == nil {
			_ = dir.Close()
		}
		if !errors.Is(err, ErrSymlink) {
			t.Errorf("OpenDirNoFollow(%q) error = %v, want ErrSymlink", path, err)
		}
	}
}
