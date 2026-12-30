package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestRunBundleUninstallPartialStep(t *testing.T) {
	app := retainedUninstallTestAppData(t)
	result := filepath.Join(t.TempDir(), "result.json")
	t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", result)
	bundle := filepath.Join(app, "BundleWorkspaces", "partial")
	if err := os.MkdirAll(filepath.Join(bundle, "scripts", "windows"), 0700); err != nil {
		t.Fatal(err)
	}
	for name, contents := range map[string]string{
		"manifest.json":               `{"id":"partial","displayName":"Partial","pages":[{"id":"main","title":"Main","sections":[{"id":"main"}]}],"uninstall":{"steps":[{"id":"cleanup","kind":"setupScript","value":"scripts/cleanup.sh"}]}}`,
		workspaceSentinelFileName:     workspaceSentinelContents,
		"scripts/cleanup.sh":          "#!/bin/sh\necho 'Kept shared folder'\nexit 10\n",
		"scripts/windows/cleanup.ps1": "Write-Output 'Kept shared folder'\nexit 10\n",
	} {
		if err := os.WriteFile(filepath.Join(bundle, name), []byte(contents), 0700); err != nil {
			t.Fatal(err)
		}
	}
	var output bytes.Buffer
	code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{
		AppDataName: "retained-logs-test", BundlePath: bundle, RemoveAppData: true, Stdout: &output,
	})
	if err != nil || code != 2 || strings.Contains(output.String(), "failed") {
		t.Fatalf("partial step: code=%d err=%v log=%s", code, err, output.String())
	}
	var summary BundleUninstallResult
	raw, err := os.ReadFile(result)
	if err != nil || json.Unmarshal(raw, &summary) != nil || summary.Status != "partial" ||
		len(summary.Results) != 1 || summary.Results[0].Status != "partial" {
		t.Fatalf("unexpected result: %s, %v", raw, err)
	}
	if _, err := os.Stat(filepath.Join(bundle, "manifest.json")); err != nil {
		t.Fatalf("lost the retry bundle: %v", err)
	}
}

func TestRunBundleUninstallPartialCleanup(t *testing.T) {
	app := retainedUninstallTestAppData(t)
	bundle := filepath.Join(app, "BundleWorkspaces", "partial")
	users := filepath.Join(userHomeDirForUninstall(), "genomes")
	runtimeDir := filepath.Join(app, "runtime", "wgsextract-cli")
	result := filepath.Join(t.TempDir(), "result.json")
	t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", result)
	for _, dir := range []string{filepath.Join(users, "scripts", "windows"), runtimeDir, filepath.Join(bundle, "pages"), filepath.Join(bundle, "scripts", "windows")} {
		if err := os.MkdirAll(dir, 0700); err != nil {
			t.Fatal(err)
		}
	}
	for path, data := range map[string]string{
		filepath.Join(bundle, "manifest.json"):                     `{"id":"partial","displayName":"Partial","defaultUsersWorkspace":"~/genomes","pages":["main.json"],"uninstall":{"steps":[{"id":"cleanup","kind":"setupScript","value":"scripts/cleanup.sh"}]}}`,
		filepath.Join(bundle, "pages", "main.json"):                `{"id":"main","title":"Main","sections":[{"id":"main"}]}`,
		filepath.Join(bundle, workspaceSentinelFileName):           workspaceSentinelContents,
		filepath.Join(bundle, "scripts", "cleanup.sh"):             "#!/bin/sh\necho 'Kept shared Pixi home'\nexit 10\n",
		filepath.Join(bundle, "scripts", "windows", "cleanup.ps1"): "Write-Output 'Kept shared Pixi home'\nexit 10\n",
		filepath.Join(users, workspaceSentinelFileName):            legacyWorkspaceSentinelContents,
		filepath.Join(users, "manifest.json"):                      `{"id":"partial","displayName":"Legacy","uninstall":{"steps":[{"id":"legacy","kind":"setupScript","value":"scripts/legacy.sh"}]}}`,
		filepath.Join(users, "scripts", "legacy.sh"):               "#!/bin/sh\nexit 0\n",
		filepath.Join(users, "scripts", "windows", "legacy.ps1"):   "exit 0\n",
		filepath.Join(users, "genome.txt"):                         "requested removal",
		filepath.Join(app, "settings.json"):                        "{}",
		filepath.Join(runtimeDir, "personal.txt"):                  "not setup content",
	} {
		if err := os.WriteFile(path, []byte(data), 0700); err != nil {
			t.Fatal(err)
		}
	}
	var output bytes.Buffer
	code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{
		AppDataName: "retained-logs-test", BundlePath: bundle, RemoveAppData: true, RemoveWorkspace: true, Stdout: &output,
	})
	if err != nil || code != 2 || !strings.Contains(output.String(), "Kept shared Pixi home") {
		t.Fatalf("code=%d err=%v log=%s", code, err, output.String())
	}
	for _, path := range []string{users, filepath.Join(app, "settings.json")} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Errorf("partial step blocked requested deletion of %s: %v", path, err)
		}
	}
	if data, err := os.ReadFile(filepath.Join(runtimeDir, "personal.txt")); err != nil || string(data) != "not setup content" {
		t.Fatalf("Go cleanup removed a file the script preserved: %q, %v", data, err)
	}
	if _, err := LoadManifestFromRoot(bundle); err != nil {
		t.Fatalf("cannot reload the bundle to retry: %v", err)
	}
	var summary BundleUninstallResult
	raw, err := os.ReadFile(result)
	if err != nil || json.Unmarshal(raw, &summary) != nil || summary.Status != "partial" ||
		// The earlier workspace's own step never runs; the installed one does there too.
		len(summary.Results) != 2 || summary.Results[1].ID != "cleanup" || summary.Results[1].Status != "partial" {
		t.Fatalf("unexpected final status: %s, %v", raw, err)
	}
}

func TestRunBundleUninstallLinkedWorkspaceParent(t *testing.T) {
	app := retainedUninstallTestAppData(t)
	outside := t.TempDir()
	resultFile := filepath.Join(t.TempDir(), "result.json")
	t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", resultFile)
	link := filepath.Join(app, "BundleWorkspaces")
	bundle := filepath.Join(link, "wgs-extract")
	if err := os.MkdirAll(app, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(outside, "wgs-extract"), 0700); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS == "windows" {
		if out, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", link, outside).CombinedOutput(); err != nil {
			t.Fatalf("create junction: %v: %s", err, out)
		}
	} else if err := os.Symlink(outside, link); err != nil {
		t.Fatal(err)
	}
	settings, err := json.Marshal(map[string]any{"usersWorkspaces": map[string]string{"wgs-extract": bundle}})
	if err != nil {
		t.Fatal(err)
	}
	for path, contents := range map[string]string{
		filepath.Join(app, "settings.json"):                   string(settings),
		filepath.Join(bundle, usersWorkspaceSentinelFileName): usersWorkspaceSentinelContents,
		filepath.Join(bundle, "data.txt"):                     "genome",
	} {
		if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
			t.Fatal(err)
		}
	}
	var output bytes.Buffer
	code, err := RunBundleUninstall(context.Background(), BundleUninstallOptions{
		AppDataName: "retained-logs-test", RemoveWorkspace: true, RemoveAppData: true,
		BundlePath: filepath.Join("..", "..", "..", "gui", "examples", "WGSExtract"), Stdout: &output,
	})
	if err != nil || code != 2 || !strings.Contains(output.String(), "Kept "+link) || strings.Contains(output.String(), "Removed "+bundle) {
		t.Fatalf("expected partial uninstall with retained link: code=%d err=%v log=%s", code, err, output.String())
	}
	if data, err := os.ReadFile(filepath.Join(bundle, "data.txt")); err != nil || string(data) != "genome" {
		t.Fatalf("lost access to retained data: %q, %v", data, err)
	}
	var result BundleUninstallResult
	data, err := os.ReadFile(resultFile)
	if err != nil || json.Unmarshal(data, &result) != nil || result.Status != "partial" || !strings.Contains(result.Error, link) {
		t.Fatalf("expected partial result naming the link: %s, %v", data, err)
	}
}

type irregularInfo struct{ os.FileInfo }

func (i irregularInfo) Mode() os.FileMode { return i.FileInfo.Mode() | os.ModeIrregular }

func TestRemoveExceptUnknownReparseFile(t *testing.T) {
	root := t.TempDir()
	file := filepath.Join(root, "placeholder")
	if err := os.WriteFile(file, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	parent, err := os.OpenRoot(root)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	cleanup := uninstallCleanup{target: root, reparse: confined.StatChildNoFollow, lstat: func(parent *os.Root, name string) (os.FileInfo, error) {
		info, err := parent.Lstat(name)
		return irregularInfo{info}, err
	}}
	kept, err := cleanup.removeEntry(parent, "placeholder", nil)
	if err != nil || !kept || len(cleanup.retained) != 1 || cleanup.retained[0].path != file {
		t.Fatalf("unknown reparse point not retained: kept=%v retained=%v err=%v", kept, cleanup.retained, err)
	}
	if data, err := os.ReadFile(file); err != nil || string(data) != "keep" {
		t.Fatalf("removed an unrecognized placeholder: %q, %v", data, err)
	}
}

func TestRemoveExceptCloudPlaceholder(t *testing.T) {
	root := t.TempDir()
	bundle := filepath.Join(root, "bundle")
	cloud := filepath.Join(bundle, "cloud")
	if err := os.MkdirAll(cloud, 0700); err != nil {
		t.Fatal(err)
	}
	parent, err := os.OpenRoot(root)
	if err != nil {
		t.Fatal(err)
	}
	defer parent.Close()
	cleanup := uninstallCleanup{target: bundle, lstat: func(parent *os.Root, name string) (os.FileInfo, error) {
		info, err := parent.Lstat(name)
		if name == "cloud" && err == nil {
			return irregularInfo{info}, nil
		}
		return info, err
	}, reparse: func(*os.File, string) (confined.FileMeta, error) {
		return confined.FileMeta{IsCloudPlaceholder: true, IsDir: true}, nil
	}}
	kept, err := cleanup.removeEntry(parent, "bundle", nil)
	if err != nil || !kept || len(cleanup.retained) != 1 || cleanup.retained[0].path != cloud ||
		!strings.Contains(cleanup.retained[0].reason, "cloud") {
		t.Fatalf("placeholder not reported: kept=%v retained=%v err=%v", kept, cleanup.retained, err)
	}
	if _, err := os.Stat(cloud); err != nil {
		t.Fatalf("unexpected placeholder deletion: %v", err)
	}
}

func TestRemoveExceptSkipsLinkedWorkspaceParent(t *testing.T) {
	app := retainedUninstallTestAppData(t)
	outside := t.TempDir()
	if err := os.MkdirAll(app, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(outside, "bundle"), 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(app, "BundleWorkspaces")
	if err := os.Symlink(outside, link); err != nil {
		if runtime.GOOS == "windows" {
			t.Skipf("symlink creation unavailable: %v", err)
		}
		t.Fatal(err)
	}
	if retained, err := removeExcept(filepath.Join(link, "bundle"), nil); err != nil || len(retained) != 1 || retained[0].path != link {
		t.Fatalf("retained=%v err=%v", retained, err)
	}
	if _, err := os.Stat(filepath.Join(outside, "bundle")); err != nil {
		t.Fatalf("removed outside folder through a workspace parent link: %v", err)
	}
}

func TestRemoveExceptDoesNotFollowLinks(t *testing.T) {
	for _, kind := range []string{"symlink", "junction"} {
		if kind == "junction" && runtime.GOOS != "windows" {
			continue
		}
		t.Run(kind, func(t *testing.T) {
			bundle := t.TempDir()
			outside := t.TempDir()
			link := filepath.Join(bundle, "linked")
			if err := os.Mkdir(filepath.Join(outside, "kept"), 0700); err != nil {
				t.Fatal(err)
			}
			userFile := filepath.Join(outside, "sibling.txt")
			if err := os.WriteFile(userFile, []byte("user data"), 0600); err != nil {
				t.Fatal(err)
			}
			if kind == "junction" {
				if out, err := exec.Command("cmd.exe", "/d", "/c", "mklink", "/J", link, outside).CombinedOutput(); err != nil {
					t.Fatalf("create junction: %v: %s", err, out)
				}
			} else if err := os.Symlink(outside, link); err != nil {
				if runtime.GOOS == "windows" {
					t.Skipf("symlink creation unavailable: %v", err)
				}
				t.Fatal(err)
			}
			if retained, err := removeExcept(bundle, []string{filepath.Join(link, "kept")}); err != nil || len(retained) != 1 || retained[0].path != link {
				t.Fatalf("retained=%v err=%v", retained, err)
			}
			if data, err := os.ReadFile(userFile); err != nil || string(data) != "user data" {
				t.Errorf("file outside bundle changed: %q, %v", data, err)
			}
			if _, err := os.Stat(filepath.Join(link, "kept")); err != nil {
				t.Errorf("lost access to the retained folder: %v", err)
			}
			if retained, err := removeExcept(bundle, nil); err != nil || len(retained) != 0 {
				t.Fatalf("retained=%v err=%v", retained, err)
			}
			if _, err := os.Lstat(link); !os.IsNotExist(err) {
				t.Errorf("unneeded link not removed: %v", err)
			}
			if _, err := os.Stat(userFile); err != nil {
				t.Errorf("unlinked through target: %v", err)
			}
		})
	}
}

func TestRemoveExceptRefusesDirectorySwappedAfterInspection(t *testing.T) {
	parent := t.TempDir()
	path := filepath.Join(parent, "bundle")
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(parent)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	replacement := filepath.Join(path, "keep")
	cleanup := uninstallCleanup{target: path, lstat: func(r *os.Root, name string) (os.FileInfo, error) {
		info, err := r.Lstat(name)
		if err == nil && name == "bundle" {
			if err := os.Rename(path, path+"-original"); err != nil {
				t.Fatal(err)
			}
			if err := os.Mkdir(path, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(replacement, []byte("keep"), 0600); err != nil {
				t.Fatal(err)
			}
		}
		return info, err
	}}
	if _, err := cleanup.removeEntry(root, "bundle", nil); err == nil {
		t.Error("accepted swapped directory")
	}
	if _, err := os.Stat(replacement); err != nil {
		t.Fatal(err)
	}
}
