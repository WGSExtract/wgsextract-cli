package server

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestViewerSettingsCacheSameStampContentChange(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.toml")
	write := func(value string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(value), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("mygenomes_library = 'first'\n")
	srv := &Server{}
	if _, _, err := srv.readViewerSettingsTOMLCached(context.Background(), path); err != nil {
		t.Fatal(err)
	}
	write("mygenomes_library = 'other'\n")
	meta, err := confined.StatPath(path, true)
	if err != nil {
		t.Fatal(err)
	}
	// Model ReFS's unchanged stamp while retaining the actual cached old bytes.
	canonical, err := filepath.EvalSymlinks(path)
	if err != nil {
		t.Fatal(err)
	}
	entry, ok := srv.settingsCache.viewerTOML[canonical]
	if !ok {
		t.Fatal("cold read did not populate cache")
	}
	entry.stamp = stampFromMeta(meta)
	srv.settingsCache.viewerTOML[canonical] = entry
	got, exists, err := srv.readViewerSettingsTOMLCached(context.Background(), path)
	if err != nil || !exists || got.MyGenomesLibrary != "other" {
		t.Fatalf("same-stamp edit returned %+v, exists=%v err=%v", got, exists, err)
	}
}

func TestBundleStateCacheSameStampContentChange(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, bundleStateFileName)
	write := func(value string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(value), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(`{"configFilePaths":{"wgs_settings":"first.toml"}}`)
	srv := &Server{}
	if got := srv.readViewerBundleSavedConfigPath(context.Background(), dir); got != "first.toml" {
		t.Fatal(got)
	}
	write(`{"configFilePaths":{"wgs_settings":"other.toml"}}`)
	meta, root, err := confined.StatEntryInRootNoFollow(dir, bundleStateFileName)
	if err != nil {
		t.Fatal(err)
	}
	key := filepath.Join(root, bundleStateFileName)
	entry, ok := srv.settingsCache.bundleState[key]
	if !ok {
		t.Fatal("cold read did not populate cache")
	}
	entry.stamp = stampFromMeta(meta)
	srv.settingsCache.bundleState[key] = entry
	if got := srv.readViewerBundleSavedConfigPath(context.Background(), dir); got != "other.toml" {
		t.Fatalf("same-stamp edit returned %q", got)
	}
}

func TestProbeContentStampSameSizeEdit(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("first"), 0600); err != nil {
		t.Fatal(err)
	}
	old := contentPathStamp(path)
	layers := configLayersStamp([]string{path})
	tools := computeToolsCacheKey(1, 1, false, toolsWatchedPaths{ActivationFile: path})
	srv := &Server{configFilePath: path, cfg: Config{ExplicitConfigFile: true}}
	classic := srv.classicToolsListConfigStamp(filepath.Dir(path), nil)
	if err := os.WriteFile(path, []byte("other"), 0600); err != nil {
		t.Fatal(err)
	}
	got := contentPathStamp(path)
	if got.Digest != sha256.Sum256([]byte("other")) || got.Digest == old.Digest {
		t.Fatalf("content not fingerprinted: %+v", got)
	}
	if layers == configLayersStamp([]string{path}) {
		t.Fatal("reference config key reused")
	}
	if classic == srv.classicToolsListConfigStamp(filepath.Dir(path), nil) {
		t.Fatal("Classic tools config key reused")
	}
	if tools == computeToolsCacheKey(1, 1, false, toolsWatchedPaths{ActivationFile: path}) {
		t.Fatal("activation key reused")
	}
}

func TestProbeStampIncludesObjectIdentity(t *testing.T) {
	path := filepath.Join(t.TempDir(), "tool")
	if err := os.WriteFile(path, []byte("tool"), 0600); err != nil {
		t.Fatal(err)
	}
	got := statPathStamp(path)
	meta, err := confined.StatPath(path, true)
	if err != nil {
		t.Fatal(err)
	}
	if !got.ID.Valid() || got.ID != meta.ObjectID() || got.CtimeNS != meta.CtimeNs {
		t.Fatalf("incomplete stamp: %+v", got)
	}
}

func BenchmarkViewerSettingsContentCache(b *testing.B) {
	for _, size := range []int{1024, 64 << 10, 1 << 20} {
		b.Run(fmt.Sprint(size), func(b *testing.B) {
			path := filepath.Join(b.TempDir(), "config.toml")
			raw := "mygenomes_library = 'library'\n#" + strings.Repeat("x", size-31)
			if err := os.WriteFile(path, []byte(raw), 0600); err != nil {
				b.Fatal(err)
			}
			srv := &Server{}
			b.ResetTimer()
			for b.Loop() {
				if _, _, err := srv.readViewerSettingsTOMLCached(context.Background(), path); err != nil {
					b.Fatal(err)
				}
			}
		})
	}
}

func TestProbeContentStampUnreadableNeverReuses(t *testing.T) {
	path := t.TempDir()
	first, second := contentPathStamp(path), contentPathStamp(path)
	if first.ReadFailure == 0 || first == second {
		t.Fatal("non-regular config yielded a reusable key")
	}
	missing := filepath.Join(path, "missing.toml")
	if contentPathStamp(missing) != contentPathStamp(missing) {
		t.Fatal("missing config yielded an unstable key")
	}
}
