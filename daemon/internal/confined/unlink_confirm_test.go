package confined

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func TestUnlinkChildIfDeletesOnlyTheConfirmedFile(t *testing.T) {
	dir := t.TempDir()
	path, moved := filepath.Join(dir, "made.bam"), filepath.Join(dir, "moved.bam")
	write := func(content string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	parent, err := os.Open(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	write("confirmed")

	refused := errors.New("changed")
	err = UnlinkChildIfNoFollow(parent, "made.bam", func(meta FileMeta) error {
		if meta.Size != int64(len("confirmed")) {
			t.Errorf("confirm got a file of %d bytes", meta.Size)
		}
		return refused
	})
	if _, serr := os.Stat(path); !errors.Is(err, refused) || serr != nil {
		t.Errorf("refused deletion: err = %v, file: %v", err, serr)
	}

	if runtime.GOOS == "windows" { // POSIX has no way to unlink an open file.
		err = UnlinkChildIfNoFollow(parent, "made.bam", func(FileMeta) error {
			if err := os.Rename(path, moved); err != nil {
				return err
			}
			write("replacement")
			return nil
		})
		if got, rerr := os.ReadFile(path); err != nil || string(got) != "replacement" {
			t.Errorf("a file that took the name after confirmation: %v, %q (%v), want it kept", err, got, rerr)
		}
		if _, serr := os.Stat(moved); !os.IsNotExist(serr) {
			t.Errorf("the confirmed file was kept: %v", serr)
		}
	}

	if err := UnlinkChildIfNoFollow(parent, "made.bam", func(FileMeta) error { return nil }); err != nil {
		t.Errorf("confirmed deletion: %v", err)
	}
	if _, serr := os.Stat(path); !os.IsNotExist(serr) {
		t.Errorf("confirmed file still there: %v", serr)
	}
}

func TestRemoveSameDirChildNoFollowRequiresCompleteIdentity(t *testing.T) {
	path := t.TempDir()
	parent, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	if err := os.Mkdir(filepath.Join(path, "state"), 0700); err != nil {
		t.Fatal(err)
	}
	original, err := StatChildNoFollow(parent, "state")
	if err != nil {
		t.Fatal(err)
	}
	other := original
	other.Ino128 = "36893488147419103239"
	if err := RemoveSameDirChildNoFollow(parent, "state", other); !errors.Is(err, ErrUnknownIdentity) {
		t.Fatalf("accepted same-index replacement: %v", err)
	}
	if err := RemoveSameDirChildNoFollow(parent, "state", original); err != nil {
		t.Fatal(err)
	}
}
