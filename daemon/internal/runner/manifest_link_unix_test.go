//go:build !windows

package runner

import (
	"context"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestManifestLinkedFolderDiagnosticUnix(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	real := filepath.Join(base, "real")
	if err := os.Mkdir(real, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(real, "manifest.json"), []byte(`{"id":"test"}`), 0600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink("real", link); err != nil {
		t.Fatal(err)
	}
	_, err = LoadManifestFromRoot(link)
	if err != nil {
		t.Fatalf("Unix bundle link admission changed: %v", err)
	}
	err = manifestFolderDiagnostic(link, confined.ErrSymlink)
	if err == nil || !strings.Contains(err.Error(), "use the real path \""+real+"\"") {
		t.Fatalf("missing link hint: %v", err)
	}
}

func TestAcceptedUnixBundleLinkKeepsManifestErrors(t *testing.T) {
	for _, content := range []string{"", "invalid JSON"} {
		t.Run(content, func(t *testing.T) {
			base, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			real := filepath.Join(base, "real")
			if err := os.Mkdir(real, 0700); err != nil {
				t.Fatal(err)
			}
			link := filepath.Join(base, "link")
			if err := os.Symlink(real, link); err != nil {
				t.Fatal(err)
			}
			if content != "" {
				if err := os.WriteFile(filepath.Join(real, "manifest.json"), []byte(content), 0600); err != nil {
					t.Fatal(err)
				}
			}
			_, original := LoadManifestFromRootWithOptions(context.Background(), link, nil)
			_, hinted := LoadManifestFromRoot(link)
			if original == nil || hinted == nil || original.Error() != hinted.Error() {
				t.Fatalf("original=%v hinted=%v", original, hinted)
			}
		})
	}
}
