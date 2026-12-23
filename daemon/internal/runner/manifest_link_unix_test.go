//go:build !windows

package runner

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestLinkedBundleParentWithLinkedManifestKeepsOriginalError(t *testing.T) {
	base, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	parent := filepath.Join(base, "real-parent")
	bundle := filepath.Join(parent, "bundle")
	if err := os.MkdirAll(bundle, 0700); err != nil {
		t.Fatal(err)
	}
	manifest := filepath.Join(bundle, "manifest.json")
	if err := os.WriteFile(manifest, []byte(`{"id":"test"}`), 0600); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(base, "linked-parent")
	if err := os.Symlink(parent, alias); err != nil {
		t.Fatal(err)
	}
	linkedBundle := filepath.Join(alias, "bundle")
	if _, err := LoadManifestFromRoot(linkedBundle); err != nil {
		t.Fatalf("accepted bundle root changed: %v", err)
	}
	if err := os.Rename(manifest, filepath.Join(bundle, "manifest-source.json")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("manifest-source.json", manifest); err != nil {
		t.Fatal(err)
	}
	_, original := LoadManifestFromRootWithOptions(context.Background(), linkedBundle, nil)
	_, hinted := LoadManifestFromRoot(linkedBundle)
	if !errors.Is(original, confined.ErrSymlink) {
		t.Fatalf("expected inner manifest link refusal: %v", original)
	}
	if hinted == nil || hinted.Error() != original.Error() {
		t.Fatalf("original=%v hinted=%v", original, hinted)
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
