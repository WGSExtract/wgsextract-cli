package server

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestProbeKeysSameSizeRestoredMtime(t *testing.T) {
	t.Setenv("WGSEXTRACT_GUI_CONFIG_PATH", "")
	path := filepath.Join(t.TempDir(), "config.toml")
	if err := os.WriteFile(path, []byte("first"), 0600); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	srv := &Server{configFilePath: path, cfg: Config{ExplicitConfigFile: true}}
	reference := configLayersStamp([]string{path})
	tools := computeToolsCacheKey(1, 1, false, toolsWatchedPaths{ActivationFile: path})
	classic := srv.classicToolsListConfigStamp(filepath.Dir(path), nil)
	if err := os.WriteFile(path, []byte("other"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, info.ModTime(), info.ModTime()); err != nil {
		t.Fatal(err)
	}
	if reference == configLayersStamp([]string{path}) {
		t.Error("reference config key reused after same-size/restored-mtime edit")
	}
	if tools == computeToolsCacheKey(1, 1, false, toolsWatchedPaths{ActivationFile: path}) {
		t.Error("activation key reused after same-size/restored-mtime edit")
	}
	if classic == srv.classicToolsListConfigStamp(filepath.Dir(path), nil) {
		t.Error("Classic tools config key reused after same-size/restored-mtime edit")
	}
}

func TestProbeKeysContainContentDigest(t *testing.T) {
	t.Setenv("WGSEXTRACT_GUI_CONFIG_PATH", "")
	path := filepath.Join(t.TempDir(), "config.toml")
	raw := []byte("setting = 'value'\n")
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	expected := statPathStamp(path)
	expected.Digest = sha256.Sum256(raw)
	h := sha256.New()
	writeStampToHash(h, expected)
	reference := computeReferenceCacheKey(1, 1, referenceWatchedPaths{ConfigLayers: []string{path}})
	if reference.ConfigLayers != string(h.Sum(nil)) {
		t.Fatal("reference key does not include the content digest")
	}
	tools := computeToolsCacheKey(1, 1, false, toolsWatchedPaths{ActivationFile: path})
	if tools.ActivationFile != expected {
		t.Fatalf("activation key does not include content digest: %+v", tools.ActivationFile)
	}
	srv := &Server{configFilePath: path, workspaceDir: filepath.Dir(path), cfg: Config{ExplicitConfigFile: true}}
	// The configured wrapper path, daemon path, workspace path and explicit
	// layer are all this file. Check the real caller, not just the helper.
	h.Reset()
	for range 4 {
		writeStampToHash(h, expected)
	}
	var want [sha256.Size]byte
	copy(want[:], h.Sum(nil))
	if got := srv.classicToolsListConfigStamp(filepath.Dir(path), nil); got != want {
		t.Fatalf("Classic config key lacks digest: got %x want %x", got, want)
	}
}

func TestProbeSymlinkedConfigCacheReuse(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "target.toml")
	link := filepath.Join(dir, "config.toml")
	if err := os.WriteFile(target, []byte("setting = 'value'\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, link); err != nil {
		t.Skipf("symlinks unavailable: %v", err)
	}
	assertProbeConfigCacheReuse(t, link)
}

func assertProbeConfigCacheReuse(t *testing.T, path string) {
	t.Helper()
	if first, second := contentPathStamp(path), contentPathStamp(path); first != second || first.Digest != sha256.Sum256([]byte("setting = 'value'\n")) {
		t.Fatalf("config key unstable or missing digest: %+v %+v", first, second)
	}
	cache := newToolsProbeCache()
	owner := buildTestWorkspaceLease(t)
	calls := 0
	key := func(epoch uint64) toolsCacheKey {
		return computeToolsCacheKey(1, epoch, false, toolsWatchedPaths{ActivationFile: path})
	}
	probe := func(workspaceSnapshot) (json.RawMessage, bool, error) {
		calls++
		return json.RawMessage(`{"ok":true}`), true, nil
	}
	for range 3 {
		if _, err := cache.getOrProbe(context.Background(), owner, false, false, key, probe); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 1 {
		t.Fatalf("config ran probe %d times, want one", calls)
	}
}
