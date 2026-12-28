package runner

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func desktopWorkspaceFixture(t *testing.T) (source, appData, users string) {
	t.Helper()
	root := t.TempDir()
	source, appData, users = filepath.Join(root, "source"), filepath.Join(root, "app-data"), filepath.Join(root, "users")
	if err := os.MkdirAll(source, 0o755); err != nil {
		t.Fatal(err)
	}
	manifest := `{"id":"workspace-fixture","displayName":"Workspace fixture","pages":[{"id":"main","title":"Main","sections":[{"id":"main","controls":[{"id":"config","kind":"configEditor","configFile":{"path":"{{bundleWorkspace}}/config.toml"}}]}]}]}`
	if err := os.WriteFile(filepath.Join(source, "manifest.json"), []byte(manifest), 0o600); err != nil {
		t.Fatal(err)
	}
	return
}

func TestPrepareDesktopWorkspaceDoesNotChmodLinkedScripts(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX execute permissions")
	}
	source, appData, users := desktopWorkspaceFixture(t)
	scripts := filepath.Join(source, "scripts")
	if err := os.Mkdir(scripts, 0o700); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(t.TempDir(), "outside")
	for _, path := range []string{target, filepath.Join(scripts, "regular.sh")} {
		if err := os.WriteFile(path, []byte("#!/bin/sh\n"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink(target, filepath.Join(scripts, "linked.sh")); err != nil {
		t.Fatal(err)
	}
	workspace, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
	if err != nil {
		t.Fatal(err)
	}
	for path, want := range map[string]os.FileMode{target: 0o600, filepath.Join(workspace, "scripts", "regular.sh"): 0o755} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if got := info.Mode().Perm(); got != want {
			t.Errorf("mode for %s = %o, want %o", path, got, want)
		}
	}
}

func TestPrepareDesktopWorkspacePreservesSettingsStateAndRuntime(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	if err := os.WriteFile(filepath.Join(source, "config.toml"), []byte("seed config"), 0o600); err != nil {
		t.Fatal(err)
	}
	workspace, gotUsers, err := PrepareDesktopWorkspace(context.Background(), source, appData, users)
	if err != nil {
		t.Fatal(err)
	}
	if gotUsers != users || !isManagedWorkspaceDir(workspace) || !isUsersWorkspaceDir(users) {
		t.Fatalf("unrecognized workspaces: %s %s", workspace, gotUsers)
	}
	kept := map[string]string{"state.json": "saved state", "config.toml": "saved config", "runtime/user-tool": "runtime", "library/user-genome": "genome"}
	for name, text := range kept {
		target := filepath.Join(workspace, name)
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(target, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.MkdirAll(filepath.Join(source, "runtime"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "runtime", "seed-tool"), []byte("new runtime seed"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "state.json"), []byte("new state seed"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(workspace, workspaceSentinelFileName), []byte(legacyWorkspaceSentinelContents), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users); err != nil {
		t.Fatal(err)
	}
	for name, want := range kept {
		raw, err := os.ReadFile(filepath.Join(workspace, name))
		if err != nil || string(raw) != want {
			t.Fatalf("%s changed: %q %v", name, raw, err)
		}
	}
}

func TestPrepareDesktopWorkspaceDoesNotClaimExistingUserData(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	if err := os.MkdirAll(users, 0o755); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(users, "genome.bam")
	if err := os.WriteFile(target, []byte("user genome"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users); err != nil {
		t.Fatal(err)
	}
	if isUsersWorkspaceDir(users) {
		t.Fatal("claimed preexisting unmarked data for uninstall")
	}
	raw, err := os.ReadFile(target)
	if err != nil || string(raw) != "user genome" {
		t.Fatalf("user data changed: %q %v", raw, err)
	}
}

func TestPrepareDesktopWorkspaceRejectsUnmanagedInternalDirectory(t *testing.T) {
	for _, marker := range []string{"", "unrelated workspace\n"} {
		t.Run(marker, func(t *testing.T) {
			source, appData, users := desktopWorkspaceFixture(t)
			workspace := filepath.Join(appData, "BundleWorkspaces", "workspace-fixture")
			if err := os.MkdirAll(workspace, 0o755); err != nil {
				t.Fatal(err)
			}
			file := filepath.Join(workspace, "keep.txt")
			if err := os.WriteFile(file, []byte("unowned data"), 0o600); err != nil {
				t.Fatal(err)
			}
			if marker != "" {
				if err := os.WriteFile(filepath.Join(workspace, workspaceSentinelFileName), []byte(marker), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, users); err == nil {
				t.Fatal("adopted unmanaged directory")
			}
			raw, err := os.ReadFile(file)
			if err != nil || string(raw) != "unowned data" {
				t.Fatalf("unowned data changed: %q %v", raw, err)
			}
		})
	}
}

func TestPrepareDesktopWorkspaceUsesMovedUsersWorkspace(t *testing.T) {
	source, appData, users := desktopWorkspaceFixture(t)
	raw, err := os.ReadFile(filepath.Join(source, "manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	var manifest map[string]any
	if err := json.Unmarshal(raw, &manifest); err != nil {
		t.Fatal(err)
	}
	manifest["defaultUsersWorkspace"] = "~/original-workspace"
	raw, err = json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(source, "manifest.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(appData, 0o755); err != nil {
		t.Fatal(err)
	}
	settings, err := json.Marshal(map[string]any{"usersWorkspaces": map[string]any{"workspace-fixture": users}, "networkConsent": "deferred"})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appData, "settings.json"), settings, 0o600); err != nil {
		t.Fatal(err)
	}
	_, got, err := PrepareDesktopWorkspace(context.Background(), source, appData, "")
	if err != nil || got != users {
		t.Fatalf("moved users workspace: %q %v", got, err)
	}
	after, err := os.ReadFile(filepath.Join(appData, "settings.json"))
	if err != nil || string(after) != string(settings) {
		t.Fatalf("settings changed: %q %v", after, err)
	}
}
