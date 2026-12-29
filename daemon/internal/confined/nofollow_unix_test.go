//go:build !windows

package confined

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"syscall"
	"testing"
	"time"
)

func realTempDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	realDir, err := filepath.EvalSymlinks(dir)
	if err != nil {
		t.Fatalf("EvalSymlinks(%s): %v", dir, err)
	}
	return realDir
}

func TestOpenDirNoFollowRefusesReplacedRootSymlink(t *testing.T) {
	base := realTempDir(t)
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
	root := realTempDir(t)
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
	dir := realTempDir(t)
	outside := filepath.Join(realTempDir(t), "outside.txt")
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

func TestCreateChildFileExclusiveNoFollowInitialModeAndConcurrentErrors(t *testing.T) {
	dir := realTempDir(t)
	parentFD, err := OpenDirNoFollow(dir)
	if err != nil {
		t.Fatalf("OpenDirNoFollow: %v", err)
	}
	defer parentFD.Close()

	// CreateChildFileExclusiveNoFollow does NOT call Chmod, so checking Lstat directly
	// verifies initial creation permissions (0600, no group/other bits) on Linux and Darwin arm64/amd64.
	f, err := CreateChildFileExclusiveNoFollow(parentFD, "private-at-creation.lock", 0o600)
	if err != nil {
		t.Fatalf("CreateChildFileExclusiveNoFollow: %v", err)
	}
	info, err := os.Lstat(filepath.Join(dir, "private-at-creation.lock"))
	_ = f.Close()
	if err != nil {
		t.Fatal(err)
	}
	if perm := info.Mode().Perm(); perm&0o077 != 0 || perm&0o600 != 0o600 {
		t.Fatalf("expected private 0600 initial creation mode (no group/other bits), got %04o", perm)
	}

	// Duplicate creation must return os.ErrExist.
	if f2, err := CreateChildFileExclusiveNoFollow(parentFD, "private-at-creation.lock", 0o600); !errors.Is(err, os.ErrExist) {
		if f2 != nil {
			_ = f2.Close()
		}
		t.Fatalf("expected os.ErrExist on duplicate exclusive create, got: %v", err)
	}

	// Existing symlink must return os.ErrExist (O_CREAT|O_EXCL|O_NOFOLLOW).
	if err := os.Symlink(filepath.Join(dir, "nonexistent"), filepath.Join(dir, "dangling.lock")); err != nil {
		t.Fatal(err)
	}
	if f3, err := CreateChildFileExclusiveNoFollow(parentFD, "dangling.lock", 0o600); !errors.Is(err, os.ErrExist) && !errors.Is(err, ErrSymlink) {
		if f3 != nil {
			_ = f3.Close()
		}
		t.Fatalf("expected os.ErrExist/ErrSymlink on dangling symlink create, got: %v", err)
	}

	// Concurrent error-returning operations must always retrieve accurate thread-local errno.
	var wg sync.WaitGroup
	errCh := make(chan error, 16)
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 0; i < 50; i++ {
				missing := fmt.Sprintf("missing-%d-%d", id, i)
				if err := UnlinkChildNoFollow(parentFD, missing); !errors.Is(err, os.ErrNotExist) {
					errCh <- fmt.Errorf("UnlinkChildNoFollow(%s): want ErrNotExist, got %v", missing, err)
					return
				}
				if _, err := CreateChildFileExclusiveNoFollow(parentFD, "private-at-creation.lock", 0o600); !errors.Is(err, os.ErrExist) {
					errCh <- fmt.Errorf("CreateChildFileExclusiveNoFollow dup: want ErrExist, got %v", err)
					return
				}
				if _, err := OpenChildDirNoFollow(parentFD, "dangling.lock"); !errors.Is(err, ErrSymlink) && !errors.Is(err, os.ErrNotExist) {
					errCh <- fmt.Errorf("OpenChildDirNoFollow symlink: want ErrSymlink, got %v", err)
					return
				}
			}
		}(g)
	}
	wg.Wait()
	close(errCh)
	for e := range errCh {
		t.Fatal(e)
	}
}

func TestWriteFileAtomicInDirPreserveMode(t *testing.T) {
	dir := realTempDir(t)
	parentFD, err := OpenDirNoFollow(dir)
	if err != nil {
		t.Fatalf("OpenDirNoFollow: %v", err)
	}
	defer parentFD.Close()

	// 1. Replacing an existing 0600 file under permissive umask 0022 preserves 0600.
	prevMask := syscall.Umask(0o022)
	defer syscall.Umask(prevMask)

	privPath := filepath.Join(dir, "private.jpg")
	if err := os.WriteFile(privPath, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(privPath, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileAtomicInDirPreserveMode(parentFD, "private.jpg", []byte("new-private")); err != nil {
		t.Fatalf("WriteFileAtomicInDirPreserveMode replace 0600: %v", err)
	}
	info, err := os.Lstat(privPath)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected replaced file mode 0600, got %04o", got)
	}

	// 2. Creating a new file under restrictive umask 0077 respects umask (0600, not 0644).
	syscall.Umask(0o077)
	if err := WriteFileAtomicInDirPreserveMode(parentFD, "new_umask.jpg", []byte("new-umask")); err != nil {
		t.Fatalf("WriteFileAtomicInDirPreserveMode new under 0077: %v", err)
	}
	newInfo, err := os.Lstat(filepath.Join(dir, "new_umask.jpg"))
	if err != nil {
		t.Fatal(err)
	}
	if got := newInfo.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected new file mode 0600 under umask 0077, got %04o", got)
	}
}

func TestReaderOpenRejectsFIFOWithoutWriter(t *testing.T) {
	dir := realTempDir(t)
	path := filepath.Join(dir, "styles.css")
	if err := syscall.Mkfifo(path, 0o600); err != nil {
		t.Fatal(err)
	}
	root, err := OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	done := make(chan error, 1)
	go func() {
		f, err := root.Open("styles.css")
		if f != nil {
			f.Close()
		}
		done <- err
	}()
	select {
	case err := <-done:
		if !errors.Is(err, ErrNotRegular) {
			t.Fatalf("got %v, want ErrNotRegular", err)
		}
	case <-time.After(time.Second):
		// Release the old blocking open before failing, so no goroutine leaks.
		writer, err := os.OpenFile(path, os.O_WRONLY|syscall.O_NONBLOCK, 0)
		if err == nil {
			writer.Close()
			<-done
		}
		t.Fatal("Reader.Open blocked on a FIFO without a writer")
	}
}
