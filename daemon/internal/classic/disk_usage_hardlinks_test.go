package classic

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRecursiveDirectoryBytesCollectsUniqueHardlinkSizes(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "a")
	if err := os.WriteFile(file, make([]byte, 4096), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Link(file, filepath.Join(root, "b")); err != nil {
		t.Skipf("hardlinks unavailable: %v", err)
	}
	if err := os.WriteFile(filepath.Join(root, "single"), []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	links := make(map[string]int64)
	got := RecursiveDirectoryBytes(root, &DiskUsageOptions{HardlinkSizes: links})
	if got != 4099 || len(links) != 1 {
		t.Fatalf("bytes=%d hardlinks=%v", got, links)
	}
	for _, size := range links {
		if size != 4096 {
			t.Fatalf("hardlink size=%d", size)
		}
	}
}
