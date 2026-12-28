//go:build windows

package library

import (
	"errors"
	"fmt"
	"path/filepath"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestCatalogUnusedDriveIsMissingNotUnreadable(t *testing.T) {
	mask, _, err := syscall.NewLazyDLL("kernel32.dll").NewProc("GetLogicalDrives").Call()
	if mask == 0 {
		t.Fatalf("GetLogicalDrives: %v", err)
	}
	for letter := 25; letter >= 3; letter-- {
		if mask&(1<<letter) != 0 {
			continue
		}
		path := fmt.Sprintf("%c:\\genomes\\sample.vcf", 'A'+letter)
		dir, err := confined.OpenDirNoFollow(filepath.Dir(path))
		if dir != nil {
			_ = dir.Close()
		}
		if !errors.Is(err, confined.ErrOutsideRoot) {
			t.Fatalf("unused-drive fixture returned %v", err)
		}
		assertMissingCatalogDependency(t, path)
		return
	}
	t.Skip("no unused drive letter")
}
