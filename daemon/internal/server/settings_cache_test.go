package server

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestViewerSettingsCacheHitsAndInvalidatesImmediately(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.toml")
	initial := "mygenomes_library = \"/data/mg1\"\nreference_library = \"/data/ref1\"\nserver_allowed_paths = [\"/data/extra1\"]\n"
	if err := os.WriteFile(cfgPath, []byte(initial), 0o600); err != nil {
		t.Fatalf("write initial config: %v", err)
	}

	var diskReads atomic.Int64
	srv := &Server{
		onSettingsDiskRead: func(kind, _ string) {
			if kind == "viewer_toml" {
				diskReads.Add(1)
			}
		},
	}

	ctx := context.Background()

	// 1. First read misses cache and reads disk once.
	s1, exists, err := srv.readViewerSettingsTOMLCached(ctx, cfgPath)
	if err != nil || !exists {
		t.Fatalf("cold readViewerSettingsTOMLCached: exists=%v err=%v", exists, err)
	}
	if s1.MyGenomesLibrary != "/data/mg1" || len(s1.ServerAllowedPaths) != 1 || s1.ServerAllowedPaths[0] != "/data/extra1" {
		t.Fatalf("unexpected parsed settings: %+v", s1)
	}
	if got := diskReads.Load(); got != 1 {
		t.Fatalf("diskReads after cold read = %d, want 1", got)
	}

	// Mutate caller slice to verify cached copy is isolated.
	s1.ServerAllowedPaths[0] = "/mutated"

	// 2. Repeated reads (simulating hot IGV byte-range streams) hit cache with 0 disk reads.
	for i := 0; i < 10; i++ {
		s2, exists2, err2 := srv.readViewerSettingsTOMLCached(ctx, cfgPath)
		if err2 != nil || !exists2 {
			t.Fatalf("cached read %d: exists=%v err=%v", i, exists2, err2)
		}
		if s2.MyGenomesLibrary != "/data/mg1" || s2.ServerAllowedPaths[0] != "/data/extra1" {
			t.Fatalf("cached read %d returned unexpected settings: %+v", i, s2)
		}
	}
	if got := diskReads.Load(); got != 1 {
		t.Fatalf("diskReads after 10 cached reads = %d, want 1", got)
	}

	// 3. Same-size edit with shifted mtime immediately invalidates cache.
	updated := "mygenomes_library = \"/data/mg2\"\nreference_library = \"/data/ref1\"\nserver_allowed_paths = [\"/data/extra2\"]\n"
	if len(updated) != len(initial) {
		t.Fatalf("test invariant: updated len %d != initial len %d", len(updated), len(initial))
	}
	if err := os.WriteFile(cfgPath, []byte(updated), 0o600); err != nil {
		t.Fatalf("rewrite config: %v", err)
	}
	future := time.Now().Add(5 * time.Second)
	if err := os.Chtimes(cfgPath, future, future); err != nil {
		t.Fatalf("chtimes: %v", err)
	}
	s3, exists3, err3 := srv.readViewerSettingsTOMLCached(ctx, cfgPath)
	if err3 != nil || !exists3 || s3.MyGenomesLibrary != "/data/mg2" || s3.ServerAllowedPaths[0] != "/data/extra2" {
		t.Fatalf("after same-size update: s=%+v exists=%v err=%v", s3, exists3, err3)
	}
	if got := diskReads.Load(); got != 2 {
		t.Fatalf("diskReads after same-size edit = %d, want 2", got)
	}

	// 4. Atomic rename replacement (new inode) immediately invalidates cache.
	staged := filepath.Join(dir, "config.toml.tmp")
	if err := os.WriteFile(staged, []byte("mygenomes_library = \"/data/mg3\"\n"), 0o600); err != nil {
		t.Fatalf("write staged: %v", err)
	}
	if err := os.Rename(staged, cfgPath); err != nil {
		t.Fatalf("rename: %v", err)
	}
	s4, exists4, err4 := srv.readViewerSettingsTOMLCached(ctx, cfgPath)
	if err4 != nil || !exists4 || s4.MyGenomesLibrary != "/data/mg3" {
		t.Fatalf("after atomic rename: s=%+v exists=%v err=%v", s4, exists4, err4)
	}
	if got := diskReads.Load(); got != 3 {
		t.Fatalf("diskReads after atomic rename = %d, want 3", got)
	}

	// 5. Malformed TOML fails closed and is never cached.
	if err := os.WriteFile(cfgPath, []byte("mygenomes_library = [unclosed\n"), 0o600); err != nil {
		t.Fatalf("write malformed: %v", err)
	}
	if _, _, err := srv.readViewerSettingsTOMLCached(ctx, cfgPath); err == nil {
		t.Fatal("expected malformed TOML to fail closed")
	}
	if _, _, err := srv.readViewerSettingsTOMLCached(ctx, cfgPath); err == nil {
		t.Fatal("expected second read of malformed TOML to still fail closed")
	}
	if got := diskReads.Load(); got != 5 {
		t.Fatalf("malformed TOML must not be cached: diskReads = %d, want 5", got)
	}

	// 6. Removing file reports missing immediately.
	if err := os.Remove(cfgPath); err != nil {
		t.Fatalf("remove config: %v", err)
	}
	_, exists5, err5 := srv.readViewerSettingsTOMLCached(ctx, cfgPath)
	if err5 != nil || exists5 {
		t.Fatalf("after delete: exists=%v err=%v, want (false, nil)", exists5, err5)
	}
}

func TestBundleStateAndEffectiveConfigCacheRaceSafety(t *testing.T) {
	dir := t.TempDir()
	statePath := filepath.Join(dir, bundleStateFileName)
	if err := os.WriteFile(statePath, []byte(`{"configFilePaths":{"wgs_settings":"/tmp/a.toml"}}`), 0o600); err != nil {
		t.Fatalf("write state.json: %v", err)
	}
	cfgPath := filepath.Join(dir, "config.toml")
	if err := os.WriteFile(cfgPath, []byte("[remote_access]\nenabled = true\npassword_hash = \"h1\"\n"), 0o600); err != nil {
		t.Fatalf("write config.toml: %v", err)
	}

	var stateReads atomic.Int64
	var docReads atomic.Int64
	srv := &Server{
		cfg: Config{
			ConfigFilePath:     cfgPath,
			ExplicitConfigFile: true,
		},
		onSettingsDiskRead: func(kind, _ string) {
			switch kind {
			case "bundle_state":
				stateReads.Add(1)
			case "config_toml":
				docReads.Add(1)
			}
		},
	}

	ctx := context.Background()
	if got := srv.readViewerBundleSavedConfigPath(ctx, dir); got != "/tmp/a.toml" {
		t.Fatalf("initial savedConfigPath = %q, want /tmp/a.toml", got)
	}
	if got := srv.readViewerBundleSavedConfigPath(ctx, dir); got != "/tmp/a.toml" {
		t.Fatalf("cached savedConfigPath = %q, want /tmp/a.toml", got)
	}
	if stateReads.Load() != 1 {
		t.Fatalf("bundle_state reads = %d, want 1", stateReads.Load())
	}

	// Update state.json and verify immediate invalidation.
	if err := os.WriteFile(statePath, []byte(`{"configFilePaths":{"wgs_settings":"/tmp/b-longer.toml"}}`), 0o600); err != nil {
		t.Fatalf("update state.json: %v", err)
	}
	if got := srv.readViewerBundleSavedConfigPath(ctx, dir); got != "/tmp/b-longer.toml" {
		t.Fatalf("updated savedConfigPath = %q, want /tmp/b-longer.toml", got)
	}
	if stateReads.Load() != 2 {
		t.Fatalf("bundle_state reads after update = %d, want 2", stateReads.Load())
	}

	// Effective config TOML doc cache + concurrent -race reads.
	doc1, err := srv.readEffectiveConfigTOMLDoc(cfgPath)
	if err != nil {
		t.Fatalf("cold readEffectiveConfigTOMLDoc: %v", err)
	}
	ra1, _ := doc1["remote_access"].(map[string]any)
	if ra1["password_hash"] != "h1" {
		t.Fatalf("unexpected remote_access: %+v", ra1)
	}
	ra1["password_hash"] = "mutated"

	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 10; j++ {
				doc, rerr := srv.readEffectiveConfigTOMLDoc(cfgPath)
				if rerr != nil {
					t.Errorf("concurrent readEffectiveConfigTOMLDoc: %v", rerr)
					return
				}
				ra, _ := doc["remote_access"].(map[string]any)
				if ra["password_hash"] != "h1" {
					t.Errorf("concurrent read got mutated password_hash: %+v", ra)
					return
				}
				ra["password_hash"] = "local-mutation"
			}
		}()
	}
	wg.Wait()
	if got := docReads.Load(); got != 81 {
		t.Fatalf("effective config content reads (cold + 80 warm) = %d, want 81", got)
	}

	// Updating config.toml immediately reflects new setting.
	if err := os.WriteFile(cfgPath, []byte("[remote_access]\nenabled = false\npassword_hash = \"h2-new\"\n"), 0o600); err != nil {
		t.Fatalf("update config.toml: %v", err)
	}
	doc2, err := srv.readEffectiveConfigTOMLDoc(cfgPath)
	if err != nil {
		t.Fatalf("updated readEffectiveConfigTOMLDoc: %v", err)
	}
	ra2, _ := doc2["remote_access"].(map[string]any)
	if ra2["enabled"] != false || ra2["password_hash"] != "h2-new" {
		t.Fatalf("after update got %+v", ra2)
	}
	if got := docReads.Load(); got != 82 {
		t.Fatalf("effective config content reads after update = %d, want 82", got)
	}
}

func TestBundleStateCacheCanonicalizesOuterSymlinkRoot(t *testing.T) {
	base := t.TempDir()
	realParent := filepath.Join(base, "private", "var", "bundles")
	realRoot := filepath.Join(realParent, "wgs-extract")
	if err := os.MkdirAll(realRoot, 0o700); err != nil {
		t.Fatalf("mkdir realRoot: %v", err)
	}
	statePath := filepath.Join(realRoot, bundleStateFileName)
	if err := os.WriteFile(statePath, []byte(`{"configFilePaths":{"wgs_settings":"/data/mac-config.toml"}}`), 0o600); err != nil {
		t.Fatalf("write state.json: %v", err)
	}

	// Simulate an outer OS directory symlink such as macOS /var -> /private/var.
	outerLink := filepath.Join(base, "var")
	if err := os.Symlink(filepath.Join(base, "private", "var"), outerLink); err != nil {
		t.Skipf("symlink creation unavailable on this platform: %v", err)
	}
	symlinkedRoot := filepath.Join(outerLink, "bundles", "wgs-extract")
	canonicalRoot, err := filepath.EvalSymlinks(realRoot)
	if err != nil {
		t.Fatalf("EvalSymlinks realRoot: %v", err)
	}
	expectedCacheKey := filepath.Join(canonicalRoot, bundleStateFileName)

	var stateReads atomic.Int64
	var seenKeyMu sync.Mutex
	var seenKeys []string
	srv := &Server{
		onSettingsDiskRead: func(kind, key string) {
			if kind == "bundle_state" {
				stateReads.Add(1)
				seenKeyMu.Lock()
				seenKeys = append(seenKeys, key)
				seenKeyMu.Unlock()
			}
		},
	}

	ctx := context.Background()

	// 1. First read through the outer symlink resolves cleanly and keys cache canonically.
	if got := srv.readViewerBundleSavedConfigPath(ctx, symlinkedRoot); got != "/data/mac-config.toml" {
		t.Fatalf("readViewerBundleSavedConfigPath(symlinkedRoot) = %q, want /data/mac-config.toml", got)
	}
	if stateReads.Load() != 1 {
		t.Fatalf("bundle_state reads after cold read = %d, want 1", stateReads.Load())
	}
	seenKeyMu.Lock()
	if len(seenKeys) != 1 || seenKeys[0] != expectedCacheKey {
		seenKeyMu.Unlock()
		t.Fatalf("expected canonical cache key %q, got %v", expectedCacheKey, seenKeys)
	}
	seenKeyMu.Unlock()

	// 2. Concurrent reads via both the symlinked root and the canonical root share
	//    the exact same cache entry with zero additional disk reads under -race.
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		root := symlinkedRoot
		if i%2 == 1 {
			root = realRoot
		}
		go func(r string) {
			defer wg.Done()
			for j := 0; j < 10; j++ {
				if got := srv.readViewerBundleSavedConfigPath(ctx, r); got != "/data/mac-config.toml" {
					t.Errorf("concurrent read(%q) = %q, want /data/mac-config.toml", r, got)
					return
				}
			}
		}(root)
	}
	wg.Wait()
	if stateReads.Load() != 1 {
		t.Fatalf("bundle_state reads across 80 cached symlink/canonical reads = %d, want 1", stateReads.Load())
	}

	// 3. Updating state.json invalidates the shared canonical cache entry immediately.
	if err := os.WriteFile(statePath, []byte(`{"configFilePaths":{"wgs_settings":"/data/mac-config-v2.toml"}}`), 0o600); err != nil {
		t.Fatalf("update state.json: %v", err)
	}
	if got := srv.readViewerBundleSavedConfigPath(ctx, symlinkedRoot); got != "/data/mac-config-v2.toml" {
		t.Fatalf("updated readViewerBundleSavedConfigPath(symlinkedRoot) = %q, want /data/mac-config-v2.toml", got)
	}
	if stateReads.Load() != 2 {
		t.Fatalf("bundle_state reads after update = %d, want 2", stateReads.Load())
	}

	// 4. An inner symlink for state.json inside the bundle root is still refused.
	outsideTarget := filepath.Join(base, "outside.json")
	if err := os.WriteFile(outsideTarget, []byte(`{"configFilePaths":{"wgs_settings":"/data/escaped.toml"}}`), 0o600); err != nil {
		t.Fatalf("write outside target: %v", err)
	}
	if err := os.Remove(statePath); err != nil {
		t.Fatalf("remove state.json: %v", err)
	}
	if err := os.Symlink(outsideTarget, statePath); err != nil {
		t.Fatalf("symlink state.json: %v", err)
	}
	if got := srv.readViewerBundleSavedConfigPath(ctx, symlinkedRoot); got != "" {
		t.Fatalf("inner symlink state.json must be refused, got %q", got)
	}
}
