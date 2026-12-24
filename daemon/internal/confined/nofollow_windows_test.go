//go:build windows

package confined

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"testing"
)

func TestReopenWindowsRootRequiresCompleteIdentity(t *testing.T) {
	path := t.TempDir()
	pin, err := StatPath(path, false)
	if err != nil {
		t.Fatal(err)
	}
	root, err := reopenWindowsRoot(path, pin)
	if err != nil {
		t.Fatalf("reopening the pinned directory: %v", err)
	}
	_ = root.Close()

	distinct := pin
	distinct.Ino128 = "340282366920938463463374607431768211455"
	unknown := pin
	unknown.Ino128Unavailable = true
	for _, invalid := range []FileMeta{distinct, unknown} {
		root, err := reopenWindowsRoot(path, invalid)
		if root != nil {
			_ = root.Close()
		}
		if !errors.Is(err, ErrSymlink) {
			t.Errorf("reopen accepted an unverified directory: %v", err)
		}
	}
}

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
