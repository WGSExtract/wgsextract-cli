//go:build !windows

package auth

import (
	"bytes"
	"context"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestWithConfinedFileLockRefusesSymlinkFIFOOnlineOnlyAndOversized(t *testing.T) {
	base := t.TempDir()
	if real, err := filepath.EvalSymlinks(base); err == nil {
		base = real
	}
	dir := filepath.Join(base, "folder")
	outside := filepath.Join(base, "outside")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outside, 0o700); err != nil {
		t.Fatal(err)
	}
	dirFD, err := confined.OpenDirNoFollow(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer dirFD.Close()

	// 1. Symlinked lock entry is refused immediately without reading/modifying outside target.
	outsideTarget := filepath.Join(outside, "target.txt")
	if err := os.WriteFile(outsideTarget, []byte("keep-me"), 0o600); err != nil {
		t.Fatal(err)
	}
	lockPath := filepath.Join(dir, ".genome-config.toml.lock")
	if err := os.Symlink(outsideTarget, lockPath); err != nil {
		t.Fatal(err)
	}
	err = WithConfinedFileLockTimeout(context.Background(), dirFD, "genome-config.toml", 200*time.Millisecond, nil, func() error {
		return nil
	})
	if !errors.Is(err, confined.ErrSymlink) {
		t.Fatalf("expected ErrSymlink on symlinked lock file, got: %v", err)
	}
	got, _ := os.ReadFile(outsideTarget)
	if string(got) != "keep-me" {
		t.Fatalf("outside target modified through lock symlink: %q", string(got))
	}
	_ = os.Remove(lockPath)

	// 2. FIFO lock entry is refused immediately without blocking.
	if err := syscall.Mkfifo(lockPath, 0o600); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		done <- WithConfinedFileLockTimeout(context.Background(), dirFD, "genome-config.toml", 200*time.Millisecond, nil, func() error {
			return nil
		})
	}()
	select {
	case err := <-done:
		if !errors.Is(err, confined.ErrNotRegular) {
			t.Fatalf("expected ErrNotRegular on FIFO lock file, got: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("WithConfinedFileLock hung on FIFO lock file")
	}
	_ = os.Remove(lockPath)

	// 3. Online-only lock file is refused without opening/hydrating.
	if err := os.WriteFile(lockPath, []byte(`{"pid":999999,"host":"x","token":"y"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	err = WithConfinedFileLockTimeout(context.Background(), dirFD, "genome-config.toml", 200*time.Millisecond, func(_ context.Context, p string) (bool, error) {
		return p == lockPath, nil
	}, func() error {
		return nil
	})
	if !errors.Is(err, confined.ErrOnlineOnly) {
		t.Fatalf("expected ErrOnlineOnly on online-only lock file, got: %v", err)
	}
	_ = os.Remove(lockPath)

	// 4. Oversized (>8 KiB) lock file is refused immediately.
	if err := os.WriteFile(lockPath, bytes.Repeat([]byte("A"), int(maxConfinedLockRecordBytes)+100), 0o600); err != nil {
		t.Fatal(err)
	}
	err = WithConfinedFileLockTimeout(context.Background(), dirFD, "genome-config.toml", 200*time.Millisecond, nil, func() error {
		return nil
	})
	if !errors.Is(err, confined.ErrTooLarge) {
		t.Fatalf("expected ErrTooLarge on oversized lock file, got: %v", err)
	}
	_ = os.Remove(lockPath)

	// 5. Abandoned regular lock from our own PID (not in heldLocks) is reclaimed cleanly.
	staleRecord, err := newLockRecord()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(lockPath, []byte(staleRecord), 0o600); err != nil {
		t.Fatal(err)
	}
	called := false
	err = WithConfinedFileLockTimeout(context.Background(), dirFD, "genome-config.toml", 500*time.Millisecond, nil, func() error {
		called = true
		return nil
	})
	if err != nil || !called {
		t.Fatalf("expected abandoned lock reclaim to succeed, called=%v err=%v", called, err)
	}
	if _, serr := os.Lstat(lockPath); !errors.Is(serr, os.ErrNotExist) {
		t.Fatalf("expected lock released after action, stat err=%v", serr)
	}
}

func TestLockProcessAlivePreservesLockOnInvalidPIDs(t *testing.T) {
	badPIDs := []int{-5, -1, 0, 1}
	if strconv.IntSize > 32 {
		for _, overflow := range []int64{math.MaxInt32 + 1, (1 << 32) - 1, (1 << 32) + 1} {
			badPIDs = append(badPIDs, int(overflow))
		}
	}
	for _, pid := range badPIDs {
		alive, known := lockProcessAlive(pid)
		if !alive || known {
			t.Fatalf("lockProcessAlive(%d) = (%v, %v), want (true, false) to preserve lock", pid, alive, known)
		}
	}
}
