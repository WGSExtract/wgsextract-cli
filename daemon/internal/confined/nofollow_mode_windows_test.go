//go:build windows

package confined

import (
	"os"
	"path/filepath"
	"testing"
)

func TestFileMetaPermissionsWindows(t *testing.T) {
	for _, tc := range []struct {
		name string
		perm os.FileMode
		dir  bool
	}{
		{"writable", 0o600, false},
		{"readonly", 0o400, false},
		{"directory", 0o700, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			path := filepath.Join(root, tc.name)
			if tc.dir {
				if err := os.Mkdir(path, tc.perm); err != nil {
					t.Fatal(err)
				}
			} else if err := os.WriteFile(path, []byte("original"), tc.perm); err != nil {
				t.Fatal(err)
			}
			info, err := os.Stat(path)
			if err != nil {
				t.Fatal(err)
			}
			parent, err := OpenDirNoFollow(root)
			if err != nil {
				t.Fatal(err)
			}
			defer parent.Close()
			meta, err := StatChildNoFollow(parent, tc.name)
			if err != nil {
				t.Fatal(err)
			}
			if got, want := meta.Mode.Perm(), info.Mode().Perm(); got != want {
				t.Errorf("metadata permissions = %03o, want os.Stat permissions %03o", got, want)
			}
		})
	}
}

func TestWriteFileAtomicInDirPreserveModeKeepsWritableWindows(t *testing.T) {
	root := t.TempDir()
	parent, err := OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	const name = "config.toml"
	path := filepath.Join(root, name)
	if err := WriteFileAtomicInDir(parent, name, []byte("threads = 2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileAtomicInDirPreserveMode(parent, name, []byte("threads = 4\n")); err != nil {
		t.Fatal(err)
	}
	if raw, err := os.ReadFile(path); err != nil || string(raw) != "threads = 4\n" {
		t.Fatalf("merged config = %q, err %v", raw, err)
	}
	// Setup must leave a merged config editable, not publish a read-only temporary file.
	if err := os.WriteFile(path, []byte("threads = 8\n"), 0o600); err != nil {
		t.Fatalf("edit config after preserving mode: %v", err)
	}
	if raw, err := os.ReadFile(path); err != nil || string(raw) != "threads = 8\n" {
		t.Fatalf("edited config = %q, err %v", raw, err)
	}
}
