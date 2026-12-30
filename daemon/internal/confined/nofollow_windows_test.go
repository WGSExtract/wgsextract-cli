//go:build windows

package confined

import (
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestReopenWindowsRootRequiresCompleteIdentity(t *testing.T) {
	dir, err := os.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	pin, err := FileHandleMeta(dir)
	if err != nil {
		t.Fatal(err)
	}
	root, err := reopenWindowsRoot(dir, pin)
	if err != nil {
		t.Fatalf("reopening the pinned directory: %v", err)
	}
	_ = root.Close()

	distinct := pin
	distinct.Ino128 = "340282366920938463463374607431768211455"
	unknown := pin
	unknown.Ino128Unavailable = true
	for _, invalid := range []struct {
		meta FileMeta
		err  error
	}{{distinct, ErrSymlink}, {unknown, ErrUnknownIdentity}} {
		root, err := reopenWindowsRoot(dir, invalid.meta)
		if root != nil {
			_ = root.Close()
		}
		if !errors.Is(err, invalid.err) {
			t.Errorf("reopening an unverified directory: %v, want %v", err, invalid.err)
		}
	}
}

// FAT32 and exFAT give a drive's top folder no file ID, so it is recognised by volume.
func TestSameVolumeRootAcceptsOnlyTheDriveTopFolder(t *testing.T) {
	open := func(path string) *os.File {
		t.Helper()
		f, err := os.Open(path)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = f.Close() })
		return f
	}
	folder := t.TempDir()
	top := filepath.VolumeName(folder) + `\`
	unknown := FileMeta{IsDir: true, Ino128Unavailable: true}
	if err := verifyDirectoryIdentity(open(top), unknown, open(top), unknown); err != nil {
		t.Errorf("drive root with no ID: %v", err)
	}
	if err := verifyDirectoryIdentity(open(folder), unknown, open(folder), unknown); !errors.Is(err, ErrUnknownIdentity) {
		t.Errorf("accepted unknown non-root: %v", err)
	}
	if !sameVolumeRoot(open(top), open(top)) {
		t.Error("the same drive's top folder was not recognised")
	}
	if sameVolumeRoot(open(top), open(folder)) || sameVolumeRoot(open(folder), open(folder)) {
		t.Error("a folder below the drive's top was accepted without a file ID")
	}
}

func TestOpenDirNoFollowDriveAnchorFallbackWindows(t *testing.T) {
	folder := t.TempDir()
	anchor := `\??\` + filepath.VolumeName(folder) + `\`
	realOpen := ntOpenHandleRaw
	t.Cleanup(func() { ntOpenHandleRaw = realOpen })
	var anchorOpens []string
	// This test must stay serial: only drive-root opens are intercepted; the
	// device-root fallback and relative traversal still use real Windows handles.
	ntOpenHandleRaw = func(parent syscall.Handle, name string, access, sharing, options uint32, dontReparse bool) (syscall.Handle, int32, error) {
		if parent == 0 {
			anchorOpens = append(anchorOpens, name)
			if !dontReparse || access != winNtDirReadAccess ||
				sharing != ntFileShareRead|ntFileShareWrite|ntFileShareDelete ||
				options != ntFileDirectoryFile|ntFileSynchronousIO {
				t.Errorf("anchor open %q changed no-follow flags or directory access", name)
			}
			if name == anchor {
				// Server 2019 / Windows 10 1809 stop at the DOS drive link.
				status := uint32(0xC000050B)
				return 0, int32(status), ErrSymlink
			}
		}
		return realOpen(parent, name, access, sharing, options, dontReparse)
	}

	dir, err := openDirNoFollow(folder)
	if err != nil {
		t.Fatalf("openDirNoFollow must retry the device root after the DOS drive link is refused: %v", err)
	}
	defer dir.Close()
	if len(anchorOpens) != 2 || anchorOpens[0] != anchor || !strings.HasPrefix(anchorOpens[1], `\Device\`) {
		t.Fatalf("anchor opens = %q, want DOS drive then device root", anchorOpens)
	}
	got, err := dir.Stat()
	if err != nil {
		t.Fatal(err)
	}
	want, err := os.Stat(folder)
	if err != nil {
		t.Fatal(err)
	}
	if !os.SameFile(got, want) {
		t.Error("fallback traversal opened a different directory")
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
