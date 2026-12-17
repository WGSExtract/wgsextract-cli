package runner

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestResolveWindowsAdminSettings(t *testing.T) {
	t.Run("defaults to UAC mode", func(t *testing.T) {
		settings, err := ResolveWindowsAdminSettings([]string{"PATH=C:\\Windows"})
		if err != nil {
			t.Fatalf("ResolveWindowsAdminSettings: %v", err)
		}
		if settings.Mode != "uac" || settings.TaskName != "" || settings.QueueDirectory != "" {
			t.Fatalf("unexpected settings: %+v", settings)
		}
	})

	t.Run("scheduled-task mode requires task name and queue directory", func(t *testing.T) {
		for _, env := range [][]string{
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task"},
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task", "WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=BrokerTask"},
			{"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task", "WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=C:\\Queue"},
		} {
			if _, err := ResolveWindowsAdminSettings(env); err == nil {
				t.Fatalf("expected error for incomplete scheduled-task env %v", env)
			}
		}
	})

	t.Run("scheduled-task mode succeeds with task and queue", func(t *testing.T) {
		settings, err := ResolveWindowsAdminSettings([]string{
			"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task",
			"WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=WGSExtractGUIWindowsAdminBroker",
			`WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=C:\tmp\broker-queue`,
		})
		if err != nil {
			t.Fatalf("ResolveWindowsAdminSettings: %v", err)
		}
		if settings.Mode != "scheduled-task" ||
			settings.TaskName != "WGSExtractGUIWindowsAdminBroker" ||
			settings.QueueDirectory != `C:\tmp\broker-queue` {
			t.Fatalf("unexpected settings: %+v", settings)
		}
	})
}

func TestWindowsCommandLineQuoting(t *testing.T) {
	got := WindowsCommandLine([]string{
		"simple",
		`C:\Program Files\WGSExtract\app`,
		`say "hello"`,
		`trailing\`,
		`spaces and trailing\`,
	})
	want := `simple "C:\Program Files\WGSExtract\app" "say \"hello\"" trailing\ "spaces and trailing\\"`
	if got != want {
		t.Fatalf("WindowsCommandLine = %q, want %q", got, want)
	}
}

func TestWindowsAdminScriptsAndPrepare(t *testing.T) {
	t.Run("launcher script quotes args and sets elevated env", func(t *testing.T) {
		script := WindowsAdminLauncherScript(
			ResolvedCommand{
				Executable: `C:\Windows\System32\powershell.exe`,
				Args:       []string{"-File", `C:\Work\O'Brien\setup.ps1`, "--flag=1"},
			},
			map[string]string{
				"WGSEXTRACT_GUI_APP_DATA": `C:\Work\O'Brien\AppData\WGSExtract-gui`,
				"FOO":                     "bar",
			},
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
		)
		for _, needle := range []string{
			"Set-Item -LiteralPath 'Env:\\FOO' -Value 'bar'",
			"Set-Item -LiteralPath 'Env:\\WGSEXTRACT_GUI_APP_DATA' -Value 'C:\\Work\\O''Brien\\AppData\\WGSExtract-gui'",
			"-FilePath 'C:\\Windows\\System32\\powershell.exe'",
			"-ArgumentList '-File C:\\Work\\O''Brien\\setup.ps1 --flag=1'",
			"-RedirectStandardOutput 'C:\\tmp\\stdout.txt'",
			"-RedirectStandardError 'C:\\tmp\\stderr.txt'",
			"Set-Content -LiteralPath 'C:\\tmp\\exit-code.txt' -Value $exitCode -Encoding ascii",
		} {
			if !strings.Contains(script, needle) {
				t.Fatalf("launcher script missing %q:\n%s", needle, script)
			}
		}
	})

	t.Run("wrapper script scheduled-task mode enqueues pending json and triggers schtasks", func(t *testing.T) {
		wrapper, err := WindowsAdminWrapperScript(
			`C:\tmp\launch.ps1`,
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			`C:\Program Files\WGSExtract`,
			WindowsAdminSettings{
				Mode:           "scheduled-task",
				TaskName:       "WGSExtractGUIWindowsAdminBroker",
				QueueDirectory: `C:\tmp\admin-queue`,
			},
			1500*time.Millisecond,
		)
		if err != nil {
			t.Fatalf("WindowsAdminWrapperScript: %v", err)
		}
		for _, needle := range []string{
			"$deadline = (Get-Date).AddSeconds(2)",
			"$requestDirectory = 'C:\\tmp\\admin-queue'",
			"($requestId + '.pending.json')",
			"launcherPath = 'C:\\tmp\\launch.ps1'",
			"stderrPath = 'C:\\tmp\\stderr.txt'",
			"exitCodePath = 'C:\\tmp\\exit-code.txt'",
			"workingDirectory = 'C:\\Program Files\\WGSExtract'",
			"& schtasks.exe /Run /TN 'WGSExtractGUIWindowsAdminBroker' | Out-Null",
			"$adminCommandCompleted = Test-Path -LiteralPath 'C:\\tmp\\exit-code.txt'",
		} {
			if !strings.Contains(wrapper, needle) {
				t.Fatalf("scheduled-task wrapper missing %q:\n%s", needle, wrapper)
			}
		}
		if strings.Contains(wrapper, "-Verb RunAs") {
			t.Fatalf("scheduled-task wrapper must not invoke UAC RunAs:\n%s", wrapper)
		}
	})

	t.Run("wrapper script uac mode uses RunAs", func(t *testing.T) {
		wrapper, err := WindowsAdminWrapperScript(
			`C:\tmp\launch.ps1`,
			`C:\tmp\stdout.txt`,
			`C:\tmp\stderr.txt`,
			`C:\tmp\exit-code.txt`,
			"",
			WindowsAdminSettings{Mode: "uac"},
			0,
		)
		if err != nil {
			t.Fatalf("WindowsAdminWrapperScript: %v", err)
		}
		if !strings.Contains(wrapper, "-Verb RunAs") {
			t.Fatalf("uac wrapper missing -Verb RunAs:\n%s", wrapper)
		}
		if strings.Contains(wrapper, "schtasks.exe") {
			t.Fatalf("uac wrapper must not reference schtasks.exe:\n%s", wrapper)
		}
	})

	t.Run("PrepareWindowsAdminCommand writes UTF-8 BOM launcher and cleans up temp dir", func(t *testing.T) {
		queueDir := filepath.Join(t.TempDir(), "queue")
		cmd, cleanup, err := PrepareWindowsAdminCommand(
			ResolvedCommand{Executable: "tool.exe", Args: []string{"--check"}},
			RunOptions{
				Cwd: t.TempDir(),
				Env: []string{
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_MODE=scheduled-task",
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_TASK=TestAdminTask",
					"WGSEXTRACT_GUI_WINDOWS_ADMIN_QUEUE=" + queueDir,
				},
				ElevatedEnv: map[string]string{"WGSEXTRACT_GUI_APP_DATA": "C:\\AppData"},
			},
		)
		if err != nil {
			t.Fatalf("PrepareWindowsAdminCommand: %v", err)
		}
		if cmd.Executable != "powershell.exe" || len(cmd.Args) < 5 || cmd.Args[3] != "-Command" {
			t.Fatalf("unexpected wrapper command: %+v", cmd)
		}
		wrapper := cmd.Args[4]
		marker := "launcherPath = '"
		idx := strings.Index(wrapper, marker)
		if idx < 0 {
			t.Fatalf("could not find launcherPath in wrapper:\n%s", wrapper)
		}
		rest := wrapper[idx+len(marker):]
		end := strings.IndexByte(rest, '\'')
		if end < 0 {
			t.Fatalf("unterminated launcherPath in wrapper")
		}
		launcherPath := rest[:end]
		raw, err := os.ReadFile(launcherPath)
		if err != nil {
			t.Fatalf("read staged launch.ps1: %v", err)
		}
		if !bytes.HasPrefix(raw, []byte{0xEF, 0xBB, 0xBF}) {
			t.Fatalf("launch.ps1 must begin with UTF-8 BOM for PowerShell 5.1")
		}
		if !strings.Contains(string(raw), "Set-Item -LiteralPath 'Env:\\WGSEXTRACT_GUI_APP_DATA'") {
			t.Fatalf("launch.ps1 missing elevated env: %s", string(raw))
		}

		tempDir := filepath.Dir(launcherPath)
		cleanup()
		if _, err := os.Stat(tempDir); !os.IsNotExist(err) {
			t.Fatalf("expected tempDir %q to be removed by cleanup, stat err=%v", tempDir, err)
		}
	})
}

func TestHasStaleSetupTools(t *testing.T) {
	bundleDir := t.TempDir()
	appDataDir := t.TempDir()
	wsDir := t.TempDir()

	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(scriptsDir, "release-tag.txt"), []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	binPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "bin", "wgsextract")
	markerPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", ".wgsextract-release-tag")
	pixiPath := filepath.Join(appDataDir, "runtime", "wgsextract-cli", "app", "pixi.toml")

	manifest := &BundleManifest{
		ID: "wgs-extract",
		Setup: &SetupSection{
			Steps: []SetupStep{
				{
					ID:                    "install",
					Kind:                  "setupScript",
					Value:                 "scripts/setup.sh",
					ToolVersionFile:       "scripts/release-tag.txt",
					InstalledVersionFile:  "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag",
					LegacyPixiVersionFile: "{{appData}}/runtime/wgsextract-cli/app/pixi.toml",
				},
				{
					ID:    "cli",
					Kind:  "pathTool",
					Value: "{{appData}}/runtime/wgsextract-cli/bin/wgsextract",
				},
			},
		},
	}

	// Missing binary & marker -> stale.
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when runtime binary and marker are missing")
	}

	if err := os.MkdirAll(filepath.Dir(binPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(binPath, []byte("#!/bin/sh\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Dir(markerPath), 0o755); err != nil {
		t.Fatal(err)
	}

	// Outdated marker (0.14.2 vs 0.17.0) -> stale.
	if err := os.WriteFile(markerPath, []byte("v0.14.2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when installed marker v0.14.2 != v0.17.0")
	}

	// Legacy pixi.toml fallback when marker is absent.
	_ = os.Remove(markerPath)
	if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.14.2\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected stale when legacy pixi.toml version is 0.14.2")
	}
	if err := os.WriteFile(pixiPath, []byte("[workspace]\nversion = \"0.17.0\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected fresh when legacy pixi.toml matches v0.17.0")
	}

	// Matching marker -> not stale.
	if err := os.WriteFile(markerPath, []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if HasStaleSetupTools(manifest, bundleDir, wsDir, appDataDir) {
		t.Fatalf("expected fresh when binary and version marker both match v0.17.0")
	}
}
