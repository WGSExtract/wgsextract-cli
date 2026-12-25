package runner

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestWorkspaceSyncPreservesAliasedStateAndRuntime(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	if err := os.WriteFile(filepath.Join(source, "State.json"), []byte(`{}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(source, "Runtime"), 0o700); err != nil {
		t.Fatal(err)
	}
	prepare := func() string {
		t.Helper()
		root, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
		if err != nil {
			t.Fatal(err)
		}
		return root
	}
	root := prepare()
	state := filepath.Join(root, "state.json")
	if _, err := os.Stat(state); os.IsNotExist(err) {
		// On case-sensitive systems, model the two names for one file with a hard link.
		if err := os.Link(filepath.Join(root, "State.json"), state); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(state, []byte(`{"saved":true}`), 0o600); err != nil {
		t.Fatal(err)
	}
	runtimeDir := filepath.Join(root, "runtime")
	if err := os.MkdirAll(runtimeDir, 0o700); err != nil {
		t.Fatal(err)
	}
	tool := filepath.Join(runtimeDir, "user-tool")
	if err := os.WriteFile(tool, []byte("installed"), 0o600); err != nil {
		t.Fatal(err)
	}
	prepare()
	for name, want := range map[string]string{filepath.Join(root, "State.json"): `{"saved":true}`, tool: "installed"} {
		if data, err := os.ReadFile(name); err != nil || string(data) != want {
			t.Errorf("replaced %s on restart: %q, %v", name, data, err)
		}
	}
}

func TestWorkspaceSyncPhysicalAliases(t *testing.T) {
	for _, alias := range []string{"relative", "symlink", "case"} {
		t.Run(alias, func(t *testing.T) {
			source, _, _ := desktopWorkspaceFixture(t)
			workspace := source
			var err error
			if alias == "relative" {
				cwd, e := os.Getwd()
				if e != nil {
					t.Fatal(e)
				}
				workspace, err = filepath.Rel(cwd, source)
			} else if alias == "case" {
				workspace = filepath.Join(filepath.Dir(source), "SOURCE")
				if _, err := os.Stat(workspace); os.IsNotExist(err) {
					t.Skip("case-sensitive filesystem")
				}
			} else {
				workspace = filepath.Join(t.TempDir(), "alias")
				err = os.Symlink(source, workspace)
				if err != nil {
					t.Skipf("symlink unavailable: %v", err)
				}
			}
			if err != nil {
				t.Fatal(err)
			}
			before, err := os.ReadFile(filepath.Join(source, "manifest.json"))
			if err != nil {
				t.Fatal(err)
			}
			if err := syncBundleSourceToWorkspace(&BundleManifest{}, source, workspace); err != nil {
				t.Fatal(err)
			}
			after, err := os.ReadFile(filepath.Join(source, "manifest.json"))
			if err != nil || string(after) != string(before) {
				t.Fatalf("source changed through alias: %q %v", after, err)
			}
		})
	}
}

func TestWorkspaceSyncRejectsNestedRoots(t *testing.T) {
	for _, direction := range []string{"destination-in-source", "source-in-destination", "aliased-parent"} {
		t.Run(direction, func(t *testing.T) {
			outer := t.TempDir()
			inner := filepath.Join(outer, "nested")
			if err := os.Mkdir(inner, 0o755); err != nil {
				t.Fatal(err)
			}
			for _, root := range []string{outer, inner} {
				if err := os.WriteFile(filepath.Join(root, "keep.txt"), []byte("user data"), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			source, destination := outer, inner
			if direction == "source-in-destination" {
				source, destination = inner, outer
			}
			if direction == "aliased-parent" {
				alias := filepath.Join(t.TempDir(), "alias")
				if err := os.Symlink(outer, alias); err != nil {
					t.Skipf("symlink unavailable: %v", err)
				}
				destination = filepath.Join(alias, "new", "workspace")
			}
			if err := syncBundleSourceToWorkspace(&BundleManifest{}, source, destination); err == nil || !strings.Contains(err.Error(), "overlap") {
				t.Fatalf("expected overlap rejection, got %v", err)
			}
			for _, root := range []string{outer, inner} {
				raw, err := os.ReadFile(filepath.Join(root, "keep.txt"))
				if err != nil || string(raw) != "user data" {
					t.Fatalf("modified root before rejecting overlap: %q %v", raw, err)
				}
			}
			if direction == "aliased-parent" {
				if _, err := os.Stat(filepath.Join(outer, "new")); !os.IsNotExist(err) {
					t.Fatalf("created nested destination: %v", err)
				}
			}
		})
	}
}

func TestWorkspaceInitializationRejectsOverlapBeforeWrites(t *testing.T) {
	for _, entrypoint := range []string{"desktop", "test-bundle"} {
		t.Run(entrypoint, func(t *testing.T) {
			source, _, users := desktopWorkspaceFixture(t)
			var err error
			if entrypoint == "desktop" {
				_, _, err = PrepareDesktopWorkspace(context.Background(), source, source, users)
			} else {
				_, _, err = prepareBundleTestWorkspace(&BundleManifest{ID: "workspace-fixture"}, source, "", users, source, nil)
			}
			if err == nil || !strings.Contains(err.Error(), "overlap") {
				t.Fatalf("expected overlap rejection, got %v", err)
			}
			for _, path := range []string{filepath.Join(source, "BundleWorkspaces"), users} {
				if _, err := os.Stat(path); !os.IsNotExist(err) {
					t.Fatalf("modified destination before overlap rejection: %s: %v", path, err)
				}
			}
		})
	}
}

func TestWorkspaceInitializationRetry(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX permissions required")
	}
	for _, entrypoint := range []string{"desktop", "test-bundle"} {
		t.Run(entrypoint, func(t *testing.T) {
			source, appData, users := desktopWorkspaceFixture(t)
			blocked := filepath.Join(source, "z-unreadable")
			if err := os.WriteFile(blocked, []byte("seed"), 0o000); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(blocked, 0o600) })
			if f, err := os.Open(blocked); err == nil {
				_ = f.Close()
				t.Skip("permissions not enforced for current user")
			}
			workspace := filepath.Join(appData, "BundleWorkspaces", "workspace-fixture")
			prepare := func() error {
				if entrypoint == "desktop" {
					_, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
					return err
				}
				_, _, err := prepareBundleTestWorkspace(&BundleManifest{ID: "workspace-fixture"}, source, "", users, appData, nil)
				return err
			}
			if err := prepare(); err == nil {
				t.Fatal("copy unexpectedly succeeded")
			}
			entries, err := os.ReadDir(workspace)
			if err != nil && !os.IsNotExist(err) {
				t.Fatal(err)
			}
			if len(entries) != 0 {
				t.Fatalf("failed initialization published partial workspace: %v", entries)
			}
			if err := os.Chmod(blocked, 0o600); err != nil {
				t.Fatal(err)
			}
			if err := prepare(); err != nil {
				t.Fatalf("retry failed: %v", err)
			}
			if !isManagedWorkspaceDir(workspace) {
				t.Fatal("successful copy lacks ownership marker")
			}
		})
	}
}

func TestWorkspaceInitializationReadOnlySource(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX permissions required")
	}
	source, appData, users := desktopWorkspaceFixture(t)
	directory := filepath.Join(source, "readonly")
	if err := os.Mkdir(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(directory, "seed.txt"), []byte("seed"), 0o444); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(directory, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(directory, 0o755) })
	workspace, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
	if workspace != "" {
		t.Cleanup(func() { _ = os.Chmod(filepath.Join(workspace, "readonly"), 0o755) })
	}
	if err != nil {
		t.Fatalf("read-only source copy failed: %v", err)
	}
	raw, err := os.ReadFile(filepath.Join(workspace, "readonly", "seed.txt"))
	if err != nil || string(raw) != "seed" {
		t.Fatalf("read-only seed not copied: %q %v", raw, err)
	}
}

func TestDesktopWorkspacePhysicalAlias(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	workspace, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
	if err != nil {
		t.Fatal(err)
	}
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	alias, err := filepath.Rel(cwd, workspace)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := PrepareDesktopWorkspace(context.Background(), alias, appData, users); err != nil {
		t.Fatal(err)
	}
	if _, err := os.ReadFile(filepath.Join(workspace, "manifest.json")); err != nil {
		t.Fatalf("desktop sync removed its source: %v", err)
	}
}

func TestBundleTestWorkspacePhysicalAlias(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	alias := filepath.Join(t.TempDir(), "alias")
	if err := os.Symlink(source, alias); err != nil {
		t.Skipf("symlink unavailable: %v", err)
	}
	_, _, err := prepareBundleTestWorkspace(&BundleManifest{ID: "workspace-fixture"}, source, alias, users, appData, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.ReadFile(filepath.Join(source, "manifest.json")); err != nil {
		t.Fatalf("shared test-bundle sync removed its source: %v", err)
	}
}
