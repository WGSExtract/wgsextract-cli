//go:build !windows

package server

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

func TestProbeConfigTraverseOnlyParent(t *testing.T) {
	// 0711 models a private home ancestor for another user; 0111 also
	// removes the owner's listing permission so ordinary non-root CI proves
	// that content reads do not require opening every ancestor for listing.
	for _, mode := range []os.FileMode{0711, 0111} {
		t.Run(fmt.Sprintf("%04o", mode), func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "parent")
			if err := os.Mkdir(dir, 0700); err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(dir, "config.toml")
			if err := os.WriteFile(path, []byte("setting = 'value'\n"), 0600); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if err := os.Chmod(dir, 0700); err != nil {
					t.Error(err)
				}
			})
			if err := os.Chmod(dir, mode); err != nil {
				t.Fatal(err)
			}
			assertProbeConfigCacheReuse(t, path)
		})
	}
}
