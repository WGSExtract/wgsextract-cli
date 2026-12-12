//go:build !windows

package confined

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestOpenDirNoFollowRefusesReplacedRootSymlink(t *testing.T) {
	base := t.TempDir()
	allowedRoot := filepath.Join(base, "allowed")
	outsideDir := filepath.Join(base, "outside")
	if err := os.MkdirAll(allowedRoot, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outsideDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(outsideDir, "secret.txt"), []byte("top-secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(allowedRoot, "ok.txt"), []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Valid canonical root opens cleanly.
	f, meta, err := OpenRegularInDirNoFollow(allowedRoot, "ok.txt", false)
	if err != nil {
		t.Fatalf("expected valid open, got: %v", err)
	}
	_ = f.Close()
	if !meta.IsRegular || meta.Size != 5 {
		t.Fatalf("unexpected meta: %+v", meta)
	}

	// Replace allowedRoot itself with a symlink pointing to outsideDir.
	if err := os.RemoveAll(allowedRoot); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideDir, allowedRoot); err != nil {
		t.Fatal(err)
	}

	if _, _, err := OpenRegularInDirNoFollow(allowedRoot, "secret.txt", false); !errors.Is(err, ErrSymlink) {
		t.Fatalf("expected ErrSymlink when root is replaced by symlink, got: %v", err)
	}
	if _, err := StatInDirNoFollow(allowedRoot, "secret.txt"); !errors.Is(err, ErrSymlink) {
		t.Fatalf("expected StatInDirNoFollow ErrSymlink on replaced root, got: %v", err)
	}
}

func TestFIFODoesNotHangStatOrOpen(t *testing.T) {
	root := t.TempDir()
	fifoPath := filepath.Join(root, "pipe.fifo")
	if err := syscall.Mkfifo(fifoPath, 0o600); err != nil {
		t.Fatalf("mkfifo: %v", err)
	}

	done := make(chan error, 1)
	go func() {
		meta, err := StatInDirNoFollow(root, "pipe.fifo")
		if err != nil {
			done <- err
			return
		}
		if meta.IsRegular {
			done <- errors.New("FIFO wrongly classified as regular file")
			return
		}
		_, _, err = OpenRegularInDirNoFollow(root, "pipe.fifo", false)
		if !errors.Is(err, ErrNotRegular) {
			done <- errors.New("expected ErrNotRegular on FIFO open, got: " + err.Error())
			return
		}
		done <- nil
	}()

	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("FIFO stat/open hung indefinitely")
	}
}

func TestWriteFileAtomicInDirAndUnlinkChildNoFollow(t *testing.T) {
	dir := t.TempDir()
	if real, err := filepath.EvalSymlinks(dir); err == nil {
		dir = real
	}
	outside := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outside, []byte("untouched"), 0o600); err != nil {
		t.Fatal(err)
	}

	parentFD, err := OpenDirNoFollow(dir)
	if err != nil {
		t.Fatalf("OpenDirNoFollow: %v", err)
	}
	defer parentFD.Close()

	// Atomic write creates file with mode 0600.
	if err := WriteFileAtomicInDir(parentFD, "state.json", []byte(`{"ok":true}`), 0o600); err != nil {
		t.Fatalf("WriteFileAtomicInDir: %v", err)
	}
	info, err := os.Lstat(filepath.Join(dir, "state.json"))
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("expected 0600 perm, got %o", perm)
	}

	// Refuses overwriting a symlink target.
	if err := os.Symlink(outside, filepath.Join(dir, "linked.json")); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileAtomicInDir(parentFD, "linked.json", []byte("bad"), 0o600); !errors.Is(err, ErrSymlink) {
		t.Fatalf("expected ErrSymlink on symlink write, got %v", err)
	}
	gotOutside, _ := os.ReadFile(outside)
	if string(gotOutside) != "untouched" {
		t.Fatalf("outside target modified through symlink: %q", string(gotOutside))
	}

	// Direct unlink removes regular file.
	if err := UnlinkChildNoFollow(parentFD, "state.json"); err != nil {
		t.Fatalf("UnlinkChildNoFollow: %v", err)
	}
	if _, err := os.Lstat(filepath.Join(dir, "state.json")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected state.json removed, got %v", err)
	}

	// Mkdir + RemoveDir child no-follow.
	if err := MkdirChildNoFollow(parentFD, "sub", 0o700); err != nil {
		t.Fatalf("MkdirChildNoFollow: %v", err)
	}
	if err := RemoveDirChildNoFollow(parentFD, "sub"); err != nil {
		t.Fatalf("RemoveDirChildNoFollow: %v", err)
	}
}
