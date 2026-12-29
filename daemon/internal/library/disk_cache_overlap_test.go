package library

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func TestStateDirOverlapLeadingParentSymlink(t *testing.T) {
	base := realTempDir(t)
	home, data := filepath.Join(base, "home", "user"), filepath.Join(base, "data")
	for _, dir := range []string{home, data} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	alias := filepath.Join(home, "alias")
	if err := os.Symlink("../../data", alias); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, state, root string
		overlap           bool
	}{
		{"missing-state-overlap", filepath.Join(alias, "future"), data, true},
		{"missing-state-separate", filepath.Join(alias, "future"), filepath.Join(data, "other"), false},
		{"missing-root-overlap", filepath.Join(data, "future", "state"), filepath.Join(alias, "future"), true},
		{"missing-root-separate", home, filepath.Join(alias, "future"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := stateDirOverlap(filepath.Join(tc.state, "library.json"), []string{tc.root})
			if err != nil || got != tc.overlap {
				t.Errorf("overlap=%v err=%v; want %v with no error", got, err, tc.overlap)
			}
			specs := resolveProtectedRootSpecs([]string{tc.root})
			if len(specs) != 1 || specs[0].uncertain {
				t.Errorf("ordinary missing root was unverifiable: %+v", specs)
			}
		})
	}
}

func TestResolveProtectedRootSpecsWithoutMaterialization(t *testing.T) {
	root := realTempDir(t)
	for _, mode := range []string{"guarded", "setup", "restore"} {
		t.Run(mode, func(t *testing.T) {
			calls := 0
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
				calls++
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("policy=%d", policy)
				}
				if mode == "setup" {
					return os.ErrPermission
				}
				err := fn()
				if mode == "restore" {
					return os.ErrPermission
				}
				return err
			})()
			specs := resolveProtectedRootSpecs([]string{root})
			if calls != 1 {
				t.Errorf("protected roots resolved without policy: calls=%d", calls)
			}
			if len(specs) != 1 || specs[0].uncertain != (mode != "guarded") {
				t.Errorf("unexpected specs: %+v", specs)
			}
			if mode != "guarded" {
				cache := filepath.Join(realTempDir(t), "cache")
				fd, err := openSafeCacheDir(cache, []string{root}, true)
				if err == nil {
					fd.Close()
					t.Error("refused resolver admitted cache creation")
				}
				if _, err := os.Stat(cache); !os.IsNotExist(err) {
					t.Errorf("refusal created cache: %v", err)
				}
			}
		})
	}
}

func TestDiskCacheOverlapRefusalRetainsDirty(t *testing.T) {
	for _, failScope := range []int{1, 2, 3, 4, 5, 6} {
		t.Run(fmt.Sprint(failScope), func(t *testing.T) {
			cache, reference := realTempDir(t), realTempDir(t)
			svc := NewService(Options{CacheDir: cache, ReferenceRoots: []string{reference}})
			defer svc.Close()
			// Keep flushes synchronous so the policy hook belongs only to this test.
			svc.cache.onDirty = nil
			if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
				t.Fatal(err)
			}
			if err := svc.flushDiskCacheSync(); err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(cache, DiskCacheFilename)
			before, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Contains(before, []byte("last_snapshot")) {
				t.Fatal("fixture has no persisted snapshot")
			}
			logs := captureMigrationLogs(t)
			scopes := 0
			restore := dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				scopes++
				if scopes >= failScope {
					return &os.PathError{Op: "private-op", Path: reference, Err: os.ErrPermission}
				}
				return fn()
			})
			defer restore()
			if err := svc.invalidateCacheDurable(); err == nil {
				t.Error("unverifiable roots reported durable invalidation success")
			}
			if !svc.cache.isDirty() {
				t.Error("unverifiable roots cleared dirty flag")
			}
			after, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if !bytes.Equal(before, after) {
				t.Error("refused lookup changed persisted cache")
			}
			if strings.Count(logs.String(), "overlap could not be verified") != 1 {
				t.Errorf("want one cache diagnostic, got %q", logs.String())
			}
			if strings.Contains(logs.String(), reference) || strings.Contains(logs.String(), "private-op") {
				t.Errorf("diagnostic leaked lookup details: %q", logs.String())
			}
			restore()
			if err := svc.flushDiskCacheSync(); err != nil {
				t.Fatal(err)
			}
			if svc.cache.isDirty() {
				t.Error("successful retry did not clear dirty")
			}
			after, err = os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Contains(after, []byte("last_snapshot")) {
				t.Error("retry retained stale snapshot")
			}
		})
	}
}

func TestCacheAdmissionOverlapDiagnosticOnce(t *testing.T) {
	for _, failScope := range []int{1, 2, 3} {
		t.Run(fmt.Sprint(failScope), func(t *testing.T) {
			root := realTempDir(t)
			logs := captureMigrationLogs(t)
			scopes := 0
			restore := dataless.SetThreadPolicyHookForTest(func(_ int32, fn func() error) error {
				scopes++
				if scopes >= failScope {
					return os.ErrPermission
				}
				return fn()
			})
			defer restore()
			svc := NewService(Options{CacheDir: filepath.Join(root, "cache"), ReferenceRoots: []string{root + "-reference"}})
			defer svc.Close()
			if strings.Count(logs.String(), "overlap could not be verified") != 1 {
				t.Errorf("want one cache diagnostic, got %q", logs.String())
			}
		})
	}
}

func TestDiskCacheExistingParentSymlinkAllowsCreatePerson(t *testing.T) {
	for _, absolute := range []bool{false, true} {
		t.Run(fmt.Sprintf("absolute=%v", absolute), func(t *testing.T) {
			base := realTempDir(t)
			genomes := filepath.Join(base, "genomes")
			state, cache := filepath.Join(base, "state"), filepath.Join(base, "cache")
			for _, dir := range []string{filepath.Join(base, "sub"), genomes, state, cache} {
				if err := os.MkdirAll(dir, 0o700); err != nil {
					t.Fatal(err)
				}
			}
			target := "sub/../genomes"
			if absolute {
				target = base + "/" + target // Preserve the raw parent segment.
			}
			alias := filepath.Join(base, "alias")
			if err := os.Symlink(target, alias); err != nil {
				t.Fatal(err)
			}
			svc := NewService(Options{
				AllowedRoots: []string{alias}, MyGenomesRoot: genomes,
				RegistryPath: filepath.Join(state, "library.json"), CacheDir: cache,
			})
			defer svc.Close()
			if _, _, ok, err := svc.cacheDirConfig(); err != nil || !ok {
				t.Errorf("existing symlink root disabled cache: ok=%v err=%v", ok, err)
			}
			snap, err := svc.Snapshot(t.Context(), SnapshotOptions{IncludeUnlisted: true})
			if err != nil {
				t.Fatal(err)
			}
			created, err := svc.CreatePerson(t.Context(), CreatePersonRequest{Version: snap.Version, Name: "Imported"})
			if err != nil {
				t.Fatalf("existing symlink root caused CreatePerson to fail: %v", err)
			}
			if created.PersonID == "" {
				t.Fatal("CreatePerson returned no person")
			}
			if _, err := os.Stat(filepath.Join(genomes, "Imported", GenomeConfigFileName)); err != nil {
				t.Fatal(err)
			}
		})
	}
}

func TestDiskCacheMissingRelativeParentSymlinkRefused(t *testing.T) {
	base := realTempDir(t)
	realNested := filepath.Join(base, "real", "nested")
	if err := os.MkdirAll(realNested, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(realNested, filepath.Join(base, "sub_link")); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(base, "alias")
	if err := os.Symlink("sub_link/../future", alias); err != nil {
		t.Fatal(err)
	}
	// Cleaning the target first would project base/future, not real/future.
	// A parent following a named component must remain unverifiable when missing.
	specs := resolveProtectedRootSpecs([]string{alias})
	if len(specs) != 1 || !specs[0].uncertain {
		t.Errorf("missing relative parent target was verified: %+v", specs)
	}
	cache := filepath.Join(base, "real", "future", "cache")
	fd, err := openSafeCacheDir(cache, []string{alias}, true)
	if err == nil {
		fd.Close()
		t.Error("missing relative parent target admitted cache creation")
	}
	if _, err := os.Stat(filepath.Dir(cache)); !os.IsNotExist(err) {
		t.Errorf("unverifiable target created a directory: %v", err)
	}
}
