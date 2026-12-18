package main

import (
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestResolveLocalLibraryCacheDir(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	t.Setenv("LOCALAPPDATA", filepath.Join(home, "local-app-data"))
	t.Setenv("XDG_DATA_HOME", filepath.Join(home, "data"))
	t.Setenv("XDG_CACHE_HOME", filepath.Join(home, "cache"))
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "cache-test")
	osCacheDir, err := os.UserCacheDir()
	if err != nil {
		t.Fatal(err)
	}
	appSupportDir := filepath.Join(home, "app-support")
	// The registry can live on another disk; only its identity, not its parent,
	// determines the local cache path.
	registry := filepath.Join(home, "mounted-library", "server", "library.json")
	sum := sha256.Sum256([]byte(registry))
	key := hex.EncodeToString(sum[:8])
	for _, tc := range []struct {
		name          string
		appSupportDir string
		cliOnly       bool
		wantBase      string
	}{
		{"desktop", appSupportDir, false, appSupportDir},
		{"desktop-default", "", false, runner.AppSupportDirectory()},
		{"cli", "", true, filepath.Join(osCacheDir, "wgsextract")},
		{"cli-with-app-support", appSupportDir, true, filepath.Join(osCacheDir, "wgsextract")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := resolveLocalLibraryCacheDir(registry, tc.appSupportDir, tc.cliOnly)
			want := filepath.Join(tc.wantBase, "library-cache", key)
			if got != want {
				t.Fatalf("cache path = %q, want %q", got, want)
			}
			if other := resolveLocalLibraryCacheDir(registry+".other", tc.appSupportDir, tc.cliOnly); other == got {
				t.Fatalf("different registries must not share a cache: %q", got)
			}
			if _, err := os.Stat(tc.wantBase); !os.IsNotExist(err) {
				t.Fatalf("resolving a cache path must not create storage: %v", err)
			}
		})
	}
}
