package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func writeMigrationFile(t *testing.T, root, name, text string) {
	t.Helper()
	file := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(file), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
}

func requireMigrationFile(t *testing.T, root, name, want string) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(root, name))
	if err != nil || string(raw) != want {
		t.Fatalf("%s: got %q, %v; want %q", name, raw, err, want)
	}
}

func legacyMigrationFixture(t *testing.T, moved bool) (source, appData, users string) {
	t.Helper()
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("USERPROFILE", root)
	t.Setenv("XDG_DATA_HOME", filepath.Join(root, "data"))
	t.Setenv("LOCALAPPDATA", filepath.Join(root, "local-data"))
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "migration-test")
	appData = AppSupportDirectory()
	source = filepath.Join(root, "source")
	users = filepath.Join(root, "legacy-users")
	manifest := `{"id":"migration-test","displayName":"Migration test","defaultUsersWorkspace":"~/legacy-users","uninstall":{"steps":[{"id":"cleanup","kind":"setupScript","value":"scripts/uninstall.sh"}]},"pages":[]}`
	for _, dir := range []string{source, users} {
		writeMigrationFile(t, dir, "manifest.json", manifest)
		// Each shipped cleanup owns a runtime relative to its own bundle root.
		writeMigrationFile(t, dir, "scripts/uninstall.sh", "#!/bin/sh\nset -eu\nrm -rf \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE/runtime\"\nprintf '%s\\n' \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE\" >> \"$WGSEXTRACT_GUI_USERS_WORKSPACE/cleanup-roots\"\n")
		writeMigrationFile(t, dir, "scripts/uninstall.ps1", "$ErrorActionPreference = 'Stop'\nRemove-Item -LiteralPath (Join-Path $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE 'runtime') -Recurse -Force\nAdd-Content -LiteralPath (Join-Path $env:WGSEXTRACT_GUI_USERS_WORKSPACE 'cleanup-roots') -Value $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE\n")
	}
	writeMigrationFile(t, users, workspaceSentinelFileName, legacyWorkspaceSentinelContents)
	if moved {
		parent := filepath.Join(root, "other-disk")
		movedUsers := filepath.Join(parent, "migration-test")
		if err := os.MkdirAll(parent, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(users, movedUsers); err != nil {
			t.Fatal(err)
		}
		users = movedUsers
		writeMigrationFile(t, users, workspaceSentinelFileName, workspaceSentinelContents)
		settings, err := json.Marshal(map[string]any{"bundleWorkspacesDirectory": parent, "unrelated": true})
		if err != nil {
			t.Fatal(err)
		}
		writeMigrationFile(t, appData, "settings.json", string(settings))
	}
	return
}

func TestPrepareDesktopWorkspaceMigratesLegacyState(t *testing.T) {
	for _, moved := range []bool{false, true} {
		name := "default"
		if moved {
			name = "moved"
		}
		t.Run(name, func(t *testing.T) {
			source, appData, users := legacyMigrationFixture(t, moved)
			legacy := `{"fieldValues":{"input":"{{bundleWorkspace}}/genomes/input.bam","nested":["{{bundleWorkspace}}/outputs",{"path":"{{bundleWorkspace}}/library"}],"number":9007199254740993},"selectedPageID":"saved","setupRun":{"status":"ok"}}`
			writeMigrationFile(t, users, "state.json", legacy)
			writeMigrationFile(t, users, "genomes/input.bam", "user data")
			writeMigrationFile(t, users, "config.toml", "user config")
			workspace, gotUsers, err := PrepareDesktopWorkspace(context.Background(), source, appData, "")
			if err != nil || gotUsers != users {
				t.Fatalf("prepare: users=%q err=%v", gotUsers, err)
			}
			raw, err := os.ReadFile(filepath.Join(workspace, "state.json"))
			if err != nil {
				t.Fatalf("legacy state was not migrated: %v", err)
			}
			var state map[string]any
			if err := json.Unmarshal(raw, &state); err != nil {
				t.Fatal(err)
			}
			fields := state["fieldValues"].(map[string]any)
			nested := fields["nested"].([]any)
			if state["selectedPageID"] != "saved" || fields["input"] != "{{usersWorkspace}}/genomes/input.bam" || nested[0] != "{{usersWorkspace}}/outputs" || nested[1].(map[string]any)["path"] != "{{usersWorkspace}}/library" || !strings.Contains(string(raw), "9007199254740993") {
				t.Fatalf("state or legacy path tokens changed incorrectly: %s", raw)
			}
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, ""); err != nil {
				t.Fatal(err)
			}
			requireMigrationFile(t, workspace, "state.json", string(raw))
			requireMigrationFile(t, users, "state.json", legacy)
			requireMigrationFile(t, users, "genomes/input.bam", "user data")
			requireMigrationFile(t, users, "config.toml", "user config")
			// Legacy scripts must remain discoverable for cleanup of pre-split runtimes.
			if !isManagedWorkspaceDir(users) {
				t.Fatal("lost legacy cleanup ownership")
			}
			writeMigrationFile(t, workspace, "runtime/tool", "new runtime")
			writeMigrationFile(t, users, "runtime/tool", "legacy runtime")
			code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{AppDataName: "migration-test", BundlePath: source, Stdout: io.Discard})
			if err != nil || code != 0 {
				t.Fatalf("uninstall: code=%d err=%v", code, err)
			}
			cleanupRoots, err := os.ReadFile(filepath.Join(users, "cleanup-roots"))
			if err != nil {
				t.Fatal(err)
			}
			roots := strings.FieldsFunc(string(cleanupRoots), func(r rune) bool { return r == '\r' || r == '\n' })
			if len(roots) != 2 || roots[0] != workspace || roots[1] != users {
				t.Fatalf("cleanup must run once for each runtime owner: %q", cleanupRoots)
			}
			if _, err := os.Stat(filepath.Join(users, "runtime")); !os.IsNotExist(err) {
				t.Fatalf("legacy runtime cleanup did not run: %v", err)
			}
			if _, err := os.Stat(workspace); !os.IsNotExist(err) {
				t.Fatalf("internal workspace remains: %v", err)
			}
			requireMigrationFile(t, users, "genomes/input.bam", "user data")
			requireMigrationFile(t, users, "config.toml", "user config")
		})
	}
}

func TestPrepareDesktopWorkspaceLegacyMigrationPreservesDestination(t *testing.T) {
	for _, legacy := range []string{`{"selectedPageID":"old"}`, `{"broken":`} {
		t.Run(legacy, func(t *testing.T) {
			source, appData, users := legacyMigrationFixture(t, false)
			writeMigrationFile(t, users, "state.json", legacy)
			workspace := filepath.Join(appData, "BundleWorkspaces", "migration-test")
			writeMigrationFile(t, workspace, workspaceSentinelFileName, workspaceSentinelContents)
			current := `{"selectedPageID":"current","fieldValues":{"input":"{{bundleWorkspace}}/current"}}`
			writeMigrationFile(t, workspace, "state.json", current)
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, ""); err != nil {
				t.Fatal(err)
			}
			requireMigrationFile(t, workspace, "state.json", current)
			requireMigrationFile(t, users, "state.json", legacy)
		})
	}
}

func TestPrepareDesktopWorkspaceLegacyMigrationRequiresMatchingBundle(t *testing.T) {
	for _, mode := range []string{"unmarked", "wrong-marker", "different-bundle", "missing-manifest"} {
		t.Run(mode, func(t *testing.T) {
			source, appData, users := legacyMigrationFixture(t, false)
			legacy := `{"selectedPageID":"unverified"}`
			writeMigrationFile(t, users, "state.json", legacy)
			switch mode {
			case "unmarked":
				if err := os.Remove(filepath.Join(users, workspaceSentinelFileName)); err != nil {
					t.Fatal(err)
				}
			case "wrong-marker":
				writeMigrationFile(t, users, workspaceSentinelFileName, "not ours\n")
			case "different-bundle":
				writeMigrationFile(t, users, "manifest.json", `{"id":"other","pages":[]}`)
			case "missing-manifest":
				if err := os.Remove(filepath.Join(users, "manifest.json")); err != nil {
					t.Fatal(err)
				}
			}
			workspace, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, "")
			if err != nil {
				t.Fatal(err)
			}
			if _, err := os.Stat(filepath.Join(workspace, "state.json")); !os.IsNotExist(err) {
				t.Fatalf("unverified state migrated: %v", err)
			}
			requireMigrationFile(t, users, "state.json", legacy)
		})
	}
}

func TestPrepareDesktopWorkspaceLegacyMigrationRecoversMalformedState(t *testing.T) {
	for _, legacy := range []string{`{"broken":`, `null`, `[]`, `{} {}`, `{} garbage`, `"text"`, `42`, `true`, ``} {
		t.Run(legacy, func(t *testing.T) {
			source, appData, users := legacyMigrationFixture(t, false)
			writeMigrationFile(t, users, "state.json", legacy)
			var warnings bytes.Buffer
			previousOutput := log.Writer()
			log.SetOutput(&warnings)
			t.Cleanup(func() { log.SetOutput(previousOutput) })
			workspace, gotUsers, err := PrepareDesktopWorkspace(context.Background(), source, appData, "")
			if err != nil || gotUsers != users {
				t.Fatalf("malformed legacy state blocked startup: users=%q err=%v", gotUsers, err)
			}
			requireMigrationFile(t, users, "state.json", legacy)
			requireMigrationFile(t, workspace, "state.json", "{}\n")
			if warning := warnings.String(); !strings.Contains(warning, "reset") || !strings.Contains(warning, filepath.Join(users, "state.json")) {
				t.Fatalf("missing recovery warning with original location: %q", warning)
			}
			warnings.Reset()
			// A second launch must not reimport the corrupt bytes or warn again,
			// even before the UI has saved any state.
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, ""); err != nil {
				t.Fatal(err)
			}
			requireMigrationFile(t, users, "state.json", legacy)
			requireMigrationFile(t, workspace, "state.json", "{}\n")
			if warnings.Len() != 0 {
				t.Fatalf("repeated corrupt state migration: %s", &warnings)
			}
			current := `{"selectedPageID":"current"}`
			writeMigrationFile(t, workspace, "state.json", current)
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, ""); err != nil {
				t.Fatal(err)
			}
			requireMigrationFile(t, workspace, "state.json", current)
			requireMigrationFile(t, users, "state.json", legacy)
		})
	}
}

func TestPrepareDesktopWorkspaceLegacyMigrationRejectsReadErrors(t *testing.T) {
	for _, mode := range []string{"directory", "too-large"} {
		t.Run(mode, func(t *testing.T) {
			source, appData, users := legacyMigrationFixture(t, false)
			var wantErr error
			switch mode {
			case "directory":
				if err := os.Mkdir(filepath.Join(users, "state.json"), 0o700); err != nil {
					t.Fatal(err)
				}
				wantErr = confined.ErrNotRegular
			case "too-large":
				writeMigrationFile(t, users, "state.json", strings.Repeat(" ", (8<<20)+1))
				wantErr = confined.ErrTooLarge
			}
			if _, _, err := PrepareDesktopWorkspace(context.Background(), source, appData, ""); !errors.Is(err, wantErr) {
				t.Fatalf("read error was treated as malformed JSON: got %v; want %v", err, wantErr)
			}
			workspace := filepath.Join(appData, "BundleWorkspaces", "migration-test")
			if _, err := os.Stat(filepath.Join(workspace, "state.json")); !os.IsNotExist(err) {
				t.Fatalf("published defaults after read error: %v", err)
			}
		})
	}
}
