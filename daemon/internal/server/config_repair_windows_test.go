//go:build windows

package server

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func configRepairFixture(t *testing.T) (Config, string) {
	t.Helper()
	root := t.TempDir()
	workspace := filepath.Join(root, "users")
	if err := os.Mkdir(workspace, 0o700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(workspace, "config.toml")
	if err := os.WriteFile(path, []byte("cpu_threads = 2\n"), 0o400); err != nil {
		t.Fatal(err)
	}
	bundle, err := filepath.Abs(filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"))
	if err != nil {
		t.Fatal(err)
	}
	appData := filepath.Join(root, "app")
	bundle, _, err = runner.PrepareDesktopWorkspace(t.Context(), bundle, appData, workspace)
	if err != nil {
		t.Fatal(err)
	}
	return Config{APIToken: "test-token", BundleRoot: bundle, WorkspaceDir: workspace,
		ConfigFilePath: path, AppSupportDir: appData,
		AppSettingsFilePath: filepath.Join(root, "settings.json")}, path
}

func startRepairServer(t *testing.T, cfg Config) *Server {
	t.Helper()
	srv, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srv.Close() })
	return srv
}

func TestStartupConfigReadOnlyRepairWindows(t *testing.T) {
	cfg, path := configRepairFixture(t)
	p, _ := syscall.UTF16PtrFromString(path)
	const originalAttrs = syscall.FILE_ATTRIBUTE_READONLY | syscall.FILE_ATTRIBUTE_HIDDEN | syscall.FILE_ATTRIBUTE_ARCHIVE
	if err := syscall.SetFileAttributes(p, originalAttrs); err != nil {
		t.Fatal(err)
	}
	srv := startRepairServer(t, cfg)
	attrs, err := syscall.GetFileAttributes(p)
	if err != nil || attrs != originalAttrs&^syscall.FILE_ATTRIBUTE_READONLY {
		t.Fatalf("attributes = %x (%v)", attrs, err)
	}
	if raw, err := os.ReadFile(path); err != nil || string(raw) != "cpu_threads = 2\n" {
		t.Fatalf("repair changed content: %q (%v)", raw, err)
	}
	if err := auth.WithSettingsFileLock(path, func(target string) error {
		return writeConfigTOMLDocAtomically(target, map[string]any{"cpu_threads": 3})
	}); err != nil {
		t.Fatal(err)
	}
	if output, err := cliWriteConfigWindows(t, path); err != nil {
		t.Fatalf("CLI save: %v\n%s", err, output)
	}
	if err := auth.WriteRemoteAccessConfig(path, false, ""); err != nil {
		t.Fatal(err)
	}
	manifest, err := runner.LoadManifestFromRoot(cfg.BundleRoot)
	if err != nil {
		t.Fatal(err)
	}
	manifest.Setup = &runner.SetupSection{Steps: []runner.SetupStep{{ID: "probe", Kind: "pathTool", Value: "cmd.exe"}}}
	summary, err := runner.RunSetup(t.Context(), manifest, cfg.BundleRoot, runner.NewProcessManager(runner.ProcessManagerOptions{}), nil,
		runner.SetupRunOptions{UsersWorkspace: cfg.WorkspaceDir, AppDataDir: cfg.AppSupportDir})
	if err != nil || summary.Status != "ok" {
		t.Fatalf("Setup: %+v (%v)", summary, err)
	}
	doc, err := readConfigTOMLDoc(path)
	if err != nil {
		t.Fatal(err)
	}
	logs, _ := doc["log_dir"].(string)
	rel, err := filepath.Rel(cfg.AppSupportDir, logs)
	if err != nil || !filepath.IsLocal(rel) {
		t.Fatalf("Setup wrote logs outside the fixture's app data: %q (%v)", logs, err)
	}
	if err := srv.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0o400); err != nil {
		t.Fatal(err)
	}
	startRepairServer(t, cfg)
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm()&0o200 != 0 {
		t.Fatalf("second startup cleared deliberate read-only: %v (%v)", info, err)
	}
	if err := writeConfigTOMLDocAtomically(path, map[string]any{"cpu_threads": 5}); err == nil || !strings.Contains(err.Error(), "Read-only") {
		t.Fatalf("save error = %v", err)
	}
}

func TestStartupConfigReadOnlyRepairLeavesOtherFilesWindows(t *testing.T) {
	for _, kind := range []string{"hardlink", "symlink", "linked workspace", "placeholder", "not active", "CLI only"} {
		t.Run(kind, func(t *testing.T) {
			cfg, path := configRepairFixture(t)
			target := path
			switch kind {
			case "hardlink":
				if err := os.Link(path, filepath.Join(filepath.Dir(path), "second.toml")); err != nil {
					t.Fatal(err)
				}
			case "symlink":
				target = filepath.Join(t.TempDir(), "outside.toml")
				if err := os.Rename(path, target); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(target, path); err != nil {
					t.Skipf("Windows symlink privilege unavailable: %v", err)
				}
			case "linked workspace":
				moved := filepath.Join(filepath.Dir(cfg.WorkspaceDir), "moved")
				if err := os.Rename(cfg.WorkspaceDir, moved); err != nil {
					t.Fatal(err)
				}
				target = filepath.Join(moved, "config.toml")
				if output, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", cfg.WorkspaceDir, moved).CombinedOutput(); err != nil {
					t.Fatalf("create workspace junction: %v: %s", err, output)
				}
			case "placeholder":
				p, _ := syscall.UTF16PtrFromString(path)
				const fileAttributeOffline = 0x1000
				if err := syscall.SetFileAttributes(p, syscall.FILE_ATTRIBUTE_READONLY|fileAttributeOffline); err != nil {
					t.Fatal(err)
				}
			case "not active":
				cfg.ConfigFilePath = filepath.Join(t.TempDir(), "other.toml")
			case "CLI only":
				cfg.CLIOnly = true
			}
			startRepairServer(t, cfg)
			info, err := os.Stat(target)
			if err != nil || info.Mode().Perm()&0o200 != 0 {
				t.Fatalf("excluded file changed: %v (%v)", info, err)
			}
			if _, err := os.Stat(cfg.AppSettingsFilePath); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("excluded config recorded completion: %v", err)
			}
		})
	}
}

func TestStartupConfigReadOnlyRepairMarkerFailureWindows(t *testing.T) {
	cfg, path := configRepairFixture(t)
	if err := os.WriteFile(cfg.AppSettingsFilePath, []byte("{}\n"), 0o400); err != nil {
		t.Fatal(err)
	}
	srv := startRepairServer(t, cfg)
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm()&0o200 != 0 {
		t.Fatalf("marker failure did not restore read-only: %v (%v)", info, err)
	}
	if err := srv.writeRemoteAccessState(false, ""); err == nil || !strings.Contains(err.Error(), "Read-only") {
		t.Fatalf("remote save error = %v", err)
	}
	if err := writeConfigTOMLDocAtomically(path, map[string]any{"cpu_threads": 3}); err == nil || !strings.Contains(err.Error(), "Read-only") {
		t.Fatalf("save error = %v", err)
	}
}

func TestStartupConfigReadOnlyRepairRecordsEachPathWindows(t *testing.T) {
	first, firstPath := configRepairFixture(t)
	second, secondPath := configRepairFixture(t)
	second.AppSettingsFilePath = first.AppSettingsFilePath
	for _, cfg := range []Config{first, second} {
		if err := startRepairServer(t, cfg).Close(); err != nil {
			t.Fatal(err)
		}
	}
	for _, path := range []string{firstPath, secondPath} {
		info, err := os.Stat(path)
		if err != nil || info.Mode().Perm()&0o200 == 0 {
			t.Fatalf("config was not repaired: %v (%v)", info, err)
		}
		if err := os.Chmod(path, 0o400); err != nil {
			t.Fatal(err)
		}
	}
	for _, cfg := range []Config{first, second} {
		startRepairServer(t, cfg)
		info, err := os.Stat(cfg.ConfigFilePath)
		if err != nil || info.Mode().Perm()&0o200 != 0 {
			t.Fatalf("repair marker was lost: %v (%v)", info, err)
		}
	}
}
