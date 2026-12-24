package runner

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// An app that was upgraded but never synced its workspace, as when it refuses newer
// data, still has the earlier release's uninstall script there.
func TestRunBundleUninstallRunsTheInstalledScriptsNotTheWorkspaces(t *testing.T) {
	const manifest = `{"id":"stale","displayName":"Stale","pages":[],"uninstall":{"steps":[{"id":"cleanup","kind":"setupScript","label":"Cleanup","value":"scripts/%s"}]}}`
	installed := "#!/bin/sh\nset -eu\ncd \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE\"\nwhile read -r item; do rm -f \"$item/ours\"; done < records\n"
	old := "#!/bin/sh\ncd \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE\"\nwhile read -r item; do rm -rf \"$item\"; done < records\n"
	folder, extension := "posix", ".sh"
	if runtime.GOOS == "windows" {
		folder, extension = "windows", ".ps1"
		installed = "$ErrorActionPreference = 'Stop'\nGet-Content (Join-Path $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE 'records') | ForEach-Object { Remove-Item -LiteralPath (Join-Path $_ 'ours') }\n"
		old = "Get-Content (Join-Path $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE 'records') | ForEach-Object { Remove-Item -Recurse -Force -LiteralPath $_ }\n"
	}
	write := func(path, text string) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name, installedScript, workspaceManifest string
		wantCode                                 int
	}{
		{"old script", installed, "uninstall.sh", 0},
		{"old manifest names another script", installed, "older.sh", 0},
		{"installed script missing", "", "uninstall.sh", 1},
		{"installed script does not parse", "if then {\n", "uninstall.sh", 1},
		{"installed script exits 2 without the partial code", "exit 2\n", "uninstall.sh", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			appData := retainedUninstallTestAppData(t)
			source := filepath.Join(root, "installed")
			workspace := filepath.Join(appData, "BundleWorkspaces", "stale")
			shared := filepath.Join(root, "shared")

			write(filepath.Join(source, "manifest.json"), fmt.Sprintf(manifest, "uninstall.sh"))
			if tc.installedScript != "" {
				write(filepath.Join(source, "scripts", folder, "uninstall"+extension), tc.installedScript)
			}
			write(filepath.Join(workspace, "manifest.json"), fmt.Sprintf(manifest, tc.workspaceManifest))
			for _, name := range []string{"uninstall", "older"} {
				write(filepath.Join(workspace, "scripts", folder, name+extension), old)
			}
			write(filepath.Join(workspace, workspaceSentinelFileName), workspaceSentinelContents)
			write(filepath.Join(workspace, "records"), shared+"\n")
			write(filepath.Join(shared, "ours"), "from Setup")
			write(filepath.Join(shared, "theirs"), "from the user")

			var output bytes.Buffer
			code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{
				AppDataName: "retained-logs-test", BundlePath: source, Stdout: &output,
			})
			if err != nil || code != tc.wantCode {
				t.Fatalf("uninstall: code=%d err=%v output=%s", code, err, output.String())
			}
			if _, err := os.Stat(filepath.Join(shared, "theirs")); err != nil {
				t.Fatalf("the workspace's old script ran: %v\n%s", err, output.String())
			}
			if _, err := os.Stat(filepath.Join(shared, "ours")); (err == nil) != (tc.wantCode != 0) {
				t.Fatalf("Setup's file: %v\n%s", err, output.String())
			}
			// The ownership records are what a retry works from.
			if _, err := os.Stat(filepath.Join(workspace, "records")); tc.wantCode != 0 && err != nil {
				t.Fatalf("cleanup continued after a failed script: %v\n%s", err, output.String())
			}
		})
	}
}

func TestRunBundleUninstallStopsAtAnUnreadableInstallManifest(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("only the Windows script reads the install manifest")
	}
	bundle, err := filepath.Abs(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
	if err != nil {
		t.Fatal(err)
	}
	appData := retainedUninstallTestAppData(t)
	workspace := filepath.Join(appData, "BundleWorkspaces", "wgs-extract")
	runtimeDir := filepath.Join(appData, "runtime", "wgsextract-cli")
	files := map[string]string{
		filepath.Join(workspace, "manifest.json"):           `{"id":"wgs-extract","displayName":"WGS Extract","pages":[]}`,
		filepath.Join(workspace, workspaceSentinelFileName): workspaceSentinelContents,
		filepath.Join(runtimeDir, "install-manifest.json"):  "{ not json",
		filepath.Join(runtimeDir, "bin", "wgsextract.cmd"):  "app",
		filepath.Join(appData, "settings.json"):             "{}",
	}
	for path, text := range files {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	var output bytes.Buffer
	code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{
		AppDataName: "retained-logs-test", BundlePath: bundle, RemoveAppData: true, Stdout: &output,
	})
	if err != nil || code != 1 || !bytes.Contains(output.Bytes(), []byte("could not read the install manifest")) {
		t.Fatalf("uninstall: code=%d err=%v output=%s", code, err, output.String())
	}
	for path := range files {
		if _, err := os.Stat(path); err != nil {
			t.Errorf("removal continued: %v\n%s", err, output.String())
		}
	}
}
