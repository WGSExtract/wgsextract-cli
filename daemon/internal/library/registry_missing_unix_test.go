//go:build !windows

package library

import (
	"errors"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestCatalogBackslashPathIsMissingNotUnreadable(t *testing.T) {
	root := realTempDir(t)
	name := `D:\genomes\sample.vcf`
	dir, err := confined.OpenDirNoFollow(root)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if _, err := confined.StatChildNoFollow(dir, name); !errors.Is(err, confined.ErrOutsideRoot) {
		t.Fatalf("backslash fixture returned %v", err)
	}
	assertMissingCatalogDependency(t, filepath.Join(root, name))
}
