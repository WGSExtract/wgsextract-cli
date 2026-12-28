package runner

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func createMinimalValidBundle(t *testing.T, dir string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(dir, "scripts"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "scripts", "ver.txt"), []byte("1.2.3\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	manifest := map[string]any{
		"id":          "test-bundle",
		"displayName": "Test Bundle",
		"summary":     "Minimal valid bundle",
		"setup": map[string]any{
			"steps": []any{
				map[string]any{
					"id":              "tool-step",
					"kind":            "pathTool",
					"label":           "Check Tool",
					"value":           "tool",
					"toolVersionFile": "scripts/ver.txt",
				},
			},
		},
		"pages": []any{
			map[string]any{
				"id":      "main",
				"title":   "Main",
				"summary": "Main page",
				"sections": []any{
					map[string]any{
						"id": "sec",
						"actions": []any{
							map[string]any{
								"id":    "run",
								"title": "Run",
								"command": map[string]any{
									"executable": "echo",
									"arguments":  []any{"hi"},
								},
							},
						},
					},
				},
			},
		},
	}
	raw, _ := json.MarshalIndent(manifest, "", "  ")
	if err := os.WriteFile(filepath.Join(dir, "manifest.json"), raw, 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestValidateBundle_DirectoryManifestZipTarGzAndFailures(t *testing.T) {
	ctx := context.Background()
	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "mybundle")
	createMinimalValidBundle(t, bundleDir)

	// 1. Valid directory and direct manifest.json path.
	m, err := ValidateBundle(ctx, bundleDir)
	if err != nil || m.ID != "test-bundle" {
		t.Fatalf("ValidateBundle(dir) = (%v, %v), want test-bundle", m, err)
	}
	m, err = ValidateBundle(ctx, filepath.Join(bundleDir, "manifest.json"))
	if err != nil || m.ID != "test-bundle" {
		t.Fatalf("ValidateBundle(manifest.json) = (%v, %v), want test-bundle", m, err)
	}

	// 2. Valid .zip archive (nested inside top-level folder).
	zipPath := filepath.Join(tmp, "bundle.zip")
	{
		zf, err := os.Create(zipPath)
		if err != nil {
			t.Fatal(err)
		}
		zw := zip.NewWriter(zf)
		for _, rel := range []string{"manifest.json", "scripts/ver.txt"} {
			data, err := os.ReadFile(filepath.Join(bundleDir, filepath.FromSlash(rel)))
			if err != nil {
				t.Fatal(err)
			}
			w, err := zw.Create("wrapped/" + rel)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := w.Write(data); err != nil {
				t.Fatal(err)
			}
		}
		_ = zw.Close()
		_ = zf.Close()
	}
	if m, err := ValidateBundle(ctx, zipPath); err != nil || m.ID != "test-bundle" {
		t.Fatalf("ValidateBundle(zip) = (%v, %v), want test-bundle", m, err)
	}

	// 3. Zip-slip rejection.
	badZip := filepath.Join(tmp, "evil.zip")
	{
		zf, _ := os.Create(badZip)
		zw := zip.NewWriter(zf)
		w, _ := zw.Create("../escape.txt")
		_, _ = w.Write([]byte("nope"))
		_ = zw.Close()
		_ = zf.Close()
	}
	if _, err := ValidateBundle(ctx, badZip); err == nil {
		t.Fatal("expected zip-slip archive to fail validation")
	}

	// 4. Valid .tar.gz archive.
	tgzPath := filepath.Join(tmp, "bundle.tar.gz")
	{
		tf, _ := os.Create(tgzPath)
		gz := gzip.NewWriter(tf)
		tw := tar.NewWriter(gz)
		for _, rel := range []string{"manifest.json", "scripts/ver.txt"} {
			data, _ := os.ReadFile(filepath.Join(bundleDir, filepath.FromSlash(rel)))
			_ = tw.WriteHeader(&tar.Header{Name: rel, Mode: 0o644, Size: int64(len(data))})
			_, _ = tw.Write(data)
		}
		_ = tw.Close()
		_ = gz.Close()
		_ = tf.Close()
	}
	if m, err := ValidateBundle(ctx, tgzPath); err != nil || m.ID != "test-bundle" {
		t.Fatalf("ValidateBundle(tar.gz) = (%v, %v), want test-bundle", m, err)
	}

	// 5. Missing toolVersionFile fails validation.
	missingVer := filepath.Join(tmp, "missing-ver")
	createMinimalValidBundle(t, missingVer)
	_ = os.Remove(filepath.Join(missingVer, "scripts", "ver.txt"))
	if _, err := ValidateBundle(ctx, missingVer); err == nil {
		t.Fatal("expected missing toolVersionFile to fail validation")
	}

	// 6. Missing platform script in scripts/windows/ fails validation.
	missingPlat := filepath.Join(tmp, "missing-plat")
	createMinimalValidBundle(t, missingPlat)
	_ = os.MkdirAll(filepath.Join(missingPlat, "scripts", "posix"), 0o755)
	_ = os.MkdirAll(filepath.Join(missingPlat, "scripts", "windows"), 0o755)
	_ = os.WriteFile(filepath.Join(missingPlat, "scripts", "posix", "run-tool.sh"), []byte("#!/bin/sh\n"), 0o755)
	badManifest, _ := os.ReadFile(filepath.Join(missingPlat, "manifest.json"))
	patched := strings.ReplaceAll(string(badManifest), `"echo"`, `"scripts/run-tool.sh"`)
	_ = os.WriteFile(filepath.Join(missingPlat, "manifest.json"), []byte(patched), 0o644)
	if _, err := ValidateBundle(ctx, missingPlat); err == nil || !strings.Contains(err.Error(), "missing required scripts: run-tool") {
		t.Fatalf("expected missing windows script error, got %v", err)
	}
}

func TestPrerequisites_MissingAndInstall(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell script fixture")
	}
	ctx := context.Background()
	tmp := t.TempDir()
	scriptDir := filepath.Join(tmp, "scripts")
	if err := os.MkdirAll(scriptDir, 0o755); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(tmp, "installed.txt")
	toolScript := filepath.Join(scriptDir, "fake-cli.sh")
	scriptBody := `#!/bin/sh
if [ "$1" = "needs" ]; then
  if [ -f "` + marker + `" ]; then
    echo '{"missing":[]}'
  else
    echo 'diagnostic line'
    echo '{"missing":[{"id":"hs37d5","kind":"genome","name":"hs37d5","installArguments":["install-ref","hs37d5"]},{"id":"manual","kind":"tool","name":"ManualTool","installArguments":null}]}'
  fi
  exit 0
fi
if [ "$1" = "install-ref" ] && [ "$2" = "hs37d5" ]; then
  echo "installing $2"
  touch "` + marker + `"
  exit 0
fi
echo "unexpected args: $*" >&2
exit 2
`
	if err := os.WriteFile(toolScript, []byte(scriptBody), 0o755); err != nil {
		t.Fatal(err)
	}

	manifest := &BundleManifest{
		ID: "prereq-fixture",
		Prerequisites: &PrerequisitesSpec{
			Command: CommandSpec{
				Executable: "{{bundleRoot}}/scripts/fake-cli.sh",
				Arguments:  []string{"needs", "--"},
			},
			Executables: map[string][]string{
				"{{bundleRoot}}/scripts/fake-cli.sh": {},
			},
		},
	}
	action := ActionSpec{
		ID:    "inspect",
		Title: "Inspect",
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/fake-cli.sh",
			Arguments:  []string{"inspect", "--input", "{{bam_path}}"},
		},
	}
	cmdCtx := CommandContext{FieldValues: map[string]any{"bam_path": "/data/sample.cram"}}
	pm := NewProcessManager(ProcessManagerOptions{})

	// 1. MissingPrerequisites returns both missing items.
	missing := MissingPrerequisites(ctx, manifest, action, cmdCtx, tmp, pm, PrerequisiteOptions{})
	if len(missing) != 2 || missing[0].ID != "hs37d5" || len(missing[0].InstallArguments) != 2 || missing[1].InstallArguments != nil {
		t.Fatalf("unexpected missing prerequisites: %+v", missing)
	}

	// 2. Uncovered executable returns empty list.
	other := ActionSpec{ID: "other", Command: &CommandSpec{Executable: "echo", Arguments: []string{"hi"}}}
	if got := MissingPrerequisites(ctx, manifest, other, cmdCtx, tmp, pm, PrerequisiteOptions{}); len(got) != 0 {
		t.Fatalf("expected empty prerequisites for uncovered action, got %+v", got)
	}

	// 3. Uninstallable item returns error.
	if _, err := InstallPrerequisite(ctx, manifest, action, "manual", cmdCtx, tmp, pm, nil, PrerequisiteOptions{}); err == nil || !strings.Contains(err.Error(), "can't install ManualTool") {
		t.Fatalf("expected uninstallable error, got %v", err)
	}

	// 4. Installable item runs fresh check's installArguments and streams events.
	var events []string
	res, err := InstallPrerequisite(ctx, manifest, action, "hs37d5", cmdCtx, tmp, pm, func(ev ActionEvent) {
		events = append(events, ev.Type)
	}, PrerequisiteOptions{})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 0 {
		t.Fatalf("InstallPrerequisite failed: res=%+v err=%v", res, err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("expected install marker to exist: %v", err)
	}

	// 5. Already-installed item completes immediately with exitCode 0 and complete event.
	events = nil
	res2, err := InstallPrerequisite(ctx, manifest, action, "hs37d5", cmdCtx, tmp, pm, func(ev ActionEvent) {
		events = append(events, ev.Type)
	}, PrerequisiteOptions{})
	if err != nil || res2.ExitCode == nil || *res2.ExitCode != 0 || len(events) != 1 || events[0] != "complete" {
		t.Fatalf("expected immediate complete for already-installed item: res=%+v events=%v err=%v", res2, events, err)
	}
}

func TestLeaveAppImageEnvironment(t *testing.T) {
	t.Setenv("APPDIR", "/tmp/.mount_WGSE123")
	t.Setenv("WGSE_TEST_PATH", "/tmp/.mount_WGSE123/usr/bin::/usr/bin:/tmp/.mount_WGSE123")
	t.Setenv("WGSE_TEST_ONLY_APP", "/tmp/.mount_WGSE123/lib")
	LeaveAppImageEnvironment()
	if got := os.Getenv("WGSE_TEST_PATH"); got != "/usr/bin" {
		t.Fatalf("WGSE_TEST_PATH = %q, want /usr/bin", got)
	}
	if _, exists := os.LookupEnv("WGSE_TEST_ONLY_APP"); exists {
		t.Fatal("expected WGSE_TEST_ONLY_APP to be unset")
	}
}

func TestUninstallKeepsLegacySettingsOnFailedMigration(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("XDG_DATA_HOME", root)
	t.Setenv("LOCALAPPDATA", root)
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", DefaultAppDataName)
	legacy := filepath.Join(ApplicationSupportDirectory(), LegacyAppDataName)
	if err := os.MkdirAll(legacy, 0o700); err != nil {
		t.Fatal(err)
	}
	src := filepath.Join(legacy, "settings.json")
	const settings = `{"theme":"dark"}`
	if err := os.WriteFile(src, []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(AppSupportDirectory(), []byte("not a directory"), 0o600); err != nil {
		t.Fatal(err)
	}
	MigrateLegacyAppData()
	if got, err := os.ReadFile(src); err != nil || string(got) != settings {
		t.Fatalf("lost legacy settings after failed migration: %q, %v", got, err)
	}
	if err := os.Remove(AppSupportDirectory()); err != nil {
		t.Fatal(err)
	}
	MigrateLegacyAppData()
	if got, err := os.ReadFile(filepath.Join(AppSupportDirectory(), "settings.json")); err != nil || string(got) != settings {
		t.Fatalf("settings not migrated on retry: %q, %v", got, err)
	}
	if _, err := os.Stat(legacy); !os.IsNotExist(err) {
		t.Fatalf("expected legacy cleanup after successful retry, got %v", err)
	}
}

func TestRunBundleUninstall_LifecycleAndUserFolderPreservation(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX shell script fixture")
	}
	ctx := context.Background()

	setupFixture := func(t *testing.T, script string) (root, bundle, appData, bundleWS, usersWS, resultFile string) {
		t.Helper()
		root = t.TempDir()
		bundle = filepath.Join(root, "bundle")
		if err := os.MkdirAll(filepath.Join(bundle, "scripts"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(bundle, "scripts", "uninstall.sh"), []byte(script), 0o755); err != nil {
			t.Fatal(err)
		}
		manifest := map[string]any{
			"id":                    "uninstall-fixture",
			"displayName":           "Uninstall Fixture",
			"summary":               "Tests uninstall",
			"defaultUsersWorkspace": "~/wgs-test-ws",
			"uninstall": map[string]any{
				"steps": []any{
					map[string]any{
						"id":    "remove-runtime",
						"kind":  "setupScript",
						"label": "Remove runtime",
						"value": "scripts/uninstall.sh",
					},
				},
			},
			"pages": []any{
				map[string]any{
					"id":      "main",
					"title":   "Main",
					"summary": "Main",
					"sections": []any{
						map[string]any{"id": "main"},
					},
				},
			},
		}
		raw, _ := json.Marshal(manifest)
		if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), raw, 0o644); err != nil {
			t.Fatal(err)
		}
		dataRoot := filepath.Join(root, "data")
		if runtime.GOOS == "darwin" {
			dataRoot = filepath.Join(root, "Library", "Application Support")
		}
		appData = filepath.Join(dataRoot, "test.app")
		bundleWS = filepath.Join(appData, "BundleWorkspaces", "uninstall-fixture")
		usersWS = filepath.Join(root, "wgs-test-ws")
		resultFile = filepath.Join(root, "result.json")
		t.Setenv("HOME", root)
		t.Setenv("XDG_DATA_HOME", filepath.Join(root, "data"))
		t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "")
		t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", resultFile)
		return
	}

	copyDir := func(src, dst string) {
		_ = filepath.Walk(src, func(p string, info os.FileInfo, err error) error {
			if err != nil {
				return err
			}
			rel, _ := filepath.Rel(src, p)
			target := filepath.Join(dst, rel)
			if info.IsDir() {
				return os.MkdirAll(target, 0o755)
			}
			b, _ := os.ReadFile(p)
			return os.WriteFile(target, b, info.Mode())
		})
	}

	// 1. No workspace -> exit 0, nothing to remove.
	t.Run("no-workspace", func(t *testing.T) {
		_, bundle, _, _, _, resultFile := setupFixture(t, "#!/bin/sh\nexit 3\n")
		var out bytes.Buffer
		code, err := RunBundleUninstall(ctx, BundleUninstallOptions{
			AppDataName: "test.app",
			BundlePath:  bundle,
			Stdout:      &out,
		})
		if err != nil || code != 0 || !strings.Contains(out.String(), "nothing to remove") {
			t.Fatalf("no-workspace: code=%d err=%v out=%q", code, err, out.String())
		}
		raw, err := os.ReadFile(resultFile)
		if err != nil {
			t.Fatal(err)
		}
		var res BundleUninstallResult
		if err := json.Unmarshal(raw, &res); err != nil || res.Status != "ok" || len(res.Results) != 0 {
			t.Fatalf("unexpected result file: %s", string(raw))
		}
	})

	// 2. Successful uninstall + --print-workspace + keeping users workspace without --remove-workspace.
	t.Run("success-keep-users-workspace", func(t *testing.T) {
		_, bundle, appData, bundleWS, usersWS, resultFile := setupFixture(t, "#!/bin/sh\necho 'removing runtime'\nrm -rf \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE/runtime\"\n")
		copyDir(bundle, bundleWS)
		_ = os.WriteFile(filepath.Join(bundleWS, ".bundle-workspace"), []byte(workspaceSentinelContents), 0o644)
		_ = os.MkdirAll(filepath.Join(bundleWS, "runtime"), 0o755)
		_ = os.MkdirAll(usersWS, 0o755)
		_ = os.WriteFile(filepath.Join(usersWS, ".users-workspace"), []byte(usersWorkspaceSentinelContents), 0o644)
		_ = os.WriteFile(filepath.Join(usersWS, "keep.txt"), []byte("user data"), 0o644)

		var printOut bytes.Buffer
		code, err := RunBundleUninstall(ctx, BundleUninstallOptions{
			AppDataName:    "test.app",
			PrintWorkspace: true,
			BundlePath:     bundle,
			Stdout:         &printOut,
		})
		if err != nil || code != 0 || strings.TrimSpace(printOut.String()) != usersWS {
			t.Fatalf("--print-workspace: code=%d err=%v out=%q want=%q", code, err, printOut.String(), usersWS)
		}

		var out bytes.Buffer
		code, err = RunBundleUninstall(ctx, BundleUninstallOptions{
			AppDataName:   "test.app",
			RemoveAppData: true,
			BundlePath:    bundle,
			Stdout:        &out,
		})
		if err != nil || code != 0 {
			t.Fatalf("uninstall failed: code=%d err=%v out=%q", code, err, out.String())
		}
		if _, err := os.Stat(appData); !os.IsNotExist(err) {
			t.Fatalf("expected appData to be removed, stat err=%v", err)
		}
		if _, err := os.Stat(filepath.Join(usersWS, "keep.txt")); err != nil {
			t.Fatalf("expected users workspace to be kept without --remove-workspace: %v", err)
		}
		raw, _ := os.ReadFile(resultFile)
		var res BundleUninstallResult
		_ = json.Unmarshal(raw, &res)
		if res.Status != "ok" || len(res.Results) != 1 || res.Results[0].ID != "remove-runtime" {
			t.Fatalf("unexpected result: %+v", res)
		}
	})

	// 3. Failed step returns exit 1 and preserves bundle workspace & appData.
	t.Run("failed-step-preserves-files", func(t *testing.T) {
		_, bundle, appData, bundleWS, _, resultFile := setupFixture(t, "#!/bin/sh\necho boom >&2\nexit 3\n")
		copyDir(bundle, bundleWS)
		_ = os.WriteFile(filepath.Join(bundleWS, ".bundle-workspace"), []byte(workspaceSentinelContents), 0o644)
		var out bytes.Buffer
		code, err := RunBundleUninstall(ctx, BundleUninstallOptions{
			AppDataName:   "test.app",
			RemoveAppData: true,
			BundlePath:    bundle,
			Stdout:        &out,
		})
		if err != nil || code != 1 {
			t.Fatalf("expected exit 1, got code=%d err=%v", code, err)
		}
		if _, err := os.Stat(filepath.Join(bundleWS, "manifest.json")); err != nil {
			t.Fatalf("expected bundleWS to remain after failure: %v", err)
		}
		if _, err := os.Stat(appData); err != nil {
			t.Fatalf("expected appData to remain after failure: %v", err)
		}
		raw, _ := os.ReadFile(resultFile)
		var res BundleUninstallResult
		_ = json.Unmarshal(raw, &res)
		if res.Status != "failed" {
			t.Fatalf("expected status=failed, got %q", res.Status)
		}
	})
}
