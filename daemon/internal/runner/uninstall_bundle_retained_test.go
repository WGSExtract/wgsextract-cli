package runner

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestRunBundleUninstallRetainedLogsAllowReinstall(t *testing.T) {
	for _, tc := range []struct {
		name            string
		removeAppData   bool
		removeWorkspace bool
		marker          string
	}{
		{name: "keep-logs", marker: workspaceSentinelContents},
		{name: "keep-logs-remove-app-data", removeAppData: true, marker: workspaceSentinelContents},
		{name: "keep-logs-legacy-marker", removeAppData: true, marker: legacyWorkspaceSentinelContents},
		{name: "remove-workspace", removeWorkspace: true, marker: workspaceSentinelContents},
		{name: "remove-all", removeWorkspace: true, removeAppData: true, marker: workspaceSentinelContents},
		{name: "unrecognized-marker", removeAppData: true, marker: "unrelated workspace\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			root := t.TempDir()
			t.Setenv("HOME", root)
			t.Setenv("USERPROFILE", root)
			t.Setenv("LOCALAPPDATA", filepath.Join(root, "data"))
			t.Setenv("XDG_DATA_HOME", filepath.Join(root, "data"))
			t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "retained-logs-test")
			t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", "")
			t.Setenv("APPDIR", "")
			source, err := filepath.Abs(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
			if err != nil {
				t.Fatal(err)
			}
			appData := AppSupportDirectory()
			workspace, users, err := PrepareDesktopWorkspace(ctx, source, appData, "")
			if err != nil {
				t.Fatal(err)
			}
			manifest, err := LoadManifestFromRootWithOptions(ctx, workspace, nil)
			if err != nil {
				t.Fatal(err)
			}
			// Run the shipped config bootstrap, but do not install the CLI or tools.
			pm := NewProcessManager(ProcessManagerOptions{})
			if err := bootstrapBundleTestConfigFiles(ctx, manifest, workspace, users, appData, pm); err != nil {
				t.Fatal(err)
			}
			configPath := filepath.Join(users, "config.toml")
			config, err := readFlatTOMLStrings(configPath)
			if err != nil {
				t.Fatal(err)
			}
			logs := filepath.Join(workspace, "logs")
			if config["log_dir"] != logs {
				t.Fatalf("shipped log_dir = %q, want %q", config["log_dir"], logs)
			}
			logFile := filepath.Join(logs, "run.log")
			if err := os.WriteFile(logFile, []byte("retained run log"), 0o600); err != nil {
				t.Fatal(err)
			}
			markerPath := filepath.Join(workspace, workspaceSentinelFileName)
			if err := os.WriteFile(markerPath, []byte(tc.marker), 0o600); err != nil {
				t.Fatal(err)
			}
			var output bytes.Buffer
			code, err := RunBundleUninstall(ctx, BundleUninstallOptions{
				AppDataName:     "retained-logs-test",
				BundlePath:      source,
				RemoveWorkspace: tc.removeWorkspace,
				RemoveAppData:   tc.removeAppData,
				Stdout:          &output,
			})
			if err != nil || code != 0 {
				t.Fatalf("uninstall: code=%d err=%v output=%s", code, err, output.String())
			}
			if _, err := os.Stat(filepath.Join(workspace, "manifest.json")); !os.IsNotExist(err) {
				t.Fatalf("uninstall left internal manifest: %v", err)
			}
			if tc.removeWorkspace {
				for _, path := range []string{workspace, users} {
					if _, err := os.Stat(path); !os.IsNotExist(err) {
						t.Fatalf("requested removal left %s: %v", path, err)
					}
				}
			} else {
				raw, err := os.ReadFile(logFile)
				if err != nil || string(raw) != "retained run log" {
					t.Fatalf("retained log changed: %q %v", raw, err)
				}
				if _, err := os.Stat(configPath); err != nil {
					t.Fatalf("retained users config: %v", err)
				}
			}
			recognized := tc.marker == workspaceSentinelContents || tc.marker == legacyWorkspaceSentinelContents
			marker, markerErr := os.ReadFile(markerPath)
			if !tc.removeWorkspace && recognized {
				if markerErr != nil || string(marker) != tc.marker {
					t.Errorf("existing ownership evidence changed: %q %v", marker, markerErr)
				}
			} else if !os.IsNotExist(markerErr) {
				t.Fatalf("uninstall retained an unnecessary or invalid marker: %q %v", marker, markerErr)
			}
			_, _, err = PrepareDesktopWorkspace(ctx, source, appData, "")
			if !recognized {
				if err == nil {
					t.Fatal("reinstall trusted retained data without valid ownership evidence")
				}
				return
			}
			if err != nil {
				t.Fatalf("reinstall after uninstall: %v", err)
			}
			if !tc.removeWorkspace {
				raw, err := os.ReadFile(logFile)
				if err != nil || string(raw) != "retained run log" {
					t.Fatalf("reinstall changed retained log: %q %v", raw, err)
				}
			}
		})
	}
}
