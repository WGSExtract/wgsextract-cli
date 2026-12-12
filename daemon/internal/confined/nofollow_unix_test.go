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
