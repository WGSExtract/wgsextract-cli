package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestDesktopJobActivityDefaultStateLifecycle(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux default state directory hierarchy")
	}
	for _, tc := range []struct {
		name        string
		preexisting int
		sharedLease bool
	}{
		{name: "clean-home"},
		{name: "existing-local", preexisting: 1},
		{name: "existing-state-home", preexisting: 2},
		{name: "existing-app-state", preexisting: 3},
		{name: "existing-activity", preexisting: 4},
		{name: "shared-activity", sharedLease: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("HOME", root)
			t.Setenv("XDG_DATA_HOME", filepath.Join(root, "app-data"))
			t.Setenv("XDG_STATE_HOME", "")
			if err := os.MkdirAll(runner.AppSupportDirectory(), 0o700); err != nil {
				t.Fatal(err)
			}
			paths := []string{
				filepath.Join(root, ".local"),
				filepath.Join(root, ".local", "state"),
				jobs.UserStateDir(),
				jobs.DefaultServerActivityDir(),
			}
			if tc.preexisting > 0 {
				if err := os.MkdirAll(paths[tc.preexisting-1], 0o700); err != nil {
					t.Fatal(err)
				}
			}
			cleanup := prepareDesktopJobActivity()
			t.Cleanup(cleanup)
			for _, path := range paths {
				if info, err := os.Stat(path); err != nil || !info.IsDir() {
					t.Fatalf("activity directory not prepared: %s: %v", path, err)
				}
			}
			lease, err := jobs.AcquireJobAdmission(false)
			if err != nil {
				t.Fatal(err)
			}
			defer lease.Release()
			if !tc.sharedLease {
				lease.Release()
			}
			cleanup()
			for i, path := range paths {
				_, err := os.Stat(path)
				if i < tc.preexisting || tc.sharedLease {
					if err != nil {
						t.Errorf("preexisting or shared directory removed: %s: %v", path, err)
					}
				} else if !os.IsNotExist(err) {
					t.Errorf("empty session directory remains: %s: %v", path, err)
				}
			}
			if tc.sharedLease {
				if _, err := os.Stat(filepath.Join(jobs.DefaultServerActivityDir(), lease.Name())); err != nil {
					t.Fatalf("shared activity marker removed: %v", err)
				}
			}
		})
	}
}

func TestDesktopShutdownPreservesSharedJobActivity(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("USERPROFILE", root)
	t.Setenv("LOCALAPPDATA", filepath.Join(root, "local-data"))
	t.Setenv("XDG_STATE_HOME", "")
	state := jobs.UserStateDir()
	if err := os.MkdirAll(state, 0o700); err != nil {
		t.Fatal(err)
	}
	cleanup := prepareDesktopJobActivity()
	other, err := jobs.AcquireJobAdmission(false)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Release()
	cleanup()
	if _, err := os.Stat(filepath.Join(jobs.DefaultServerActivityDir(), other.Name())); err != nil {
		t.Fatalf("lost another server's activity marker: %v", err)
	}
	other.Release()
	// Both directories already exist for the next session, even if empty.
	cleanup = prepareDesktopJobActivity()
	cleanup()
	if _, err := os.Stat(jobs.DefaultServerActivityDir()); err != nil {
		t.Fatalf("pre-existing activity directory removed: %v", err)
	}
}

func TestRunServeManagedWorkspaceSetupUninstall(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("USERPROFILE", root)
	t.Setenv("LOCALAPPDATA", filepath.Join(root, "local-data"))
	t.Setenv("XDG_DATA_HOME", "")
	t.Setenv("XDG_STATE_HOME", "")
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "lifecycle-test")
	appData := runner.AppSupportDirectory()
	source := filepath.Join(root, "bundle-source")
	users := filepath.Join(root, "users")
	portFile := filepath.Join(root, "port")
	t.Setenv("GFC_PORT_FILE", portFile)
	token := strings.Repeat("t", 32)
	t.Setenv("GFC_API_TOKEN", token)
	if err := os.MkdirAll(filepath.Join(source, "scripts"), 0o755); err != nil {
		t.Fatal(err)
	}
	manifest := `{"id":"lifecycle-test","displayName":"Lifecycle test","defaultUsersWorkspace":"~/users","setup":{"steps":[{"id":"setup","kind":"setupScript","value":"scripts/setup.sh"}]},"uninstall":{"steps":[{"id":"cleanup","kind":"setupScript","value":"scripts/uninstall.sh"}]},"pages":[{"id":"main","title":"Main","sections":[{"id":"main"}]}]}`
	files := map[string]string{
		"scripts/setup.ps1": `$ErrorActionPreference = "Stop"
[IO.File]::WriteAllText((Join-Path $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE "setup-ran"), "setup")
`,
		"scripts/uninstall.ps1": `$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath (Join-Path $env:WGSEXTRACT_GUI_BUNDLE_WORKSPACE "setup-ran"))) { throw "setup did not run" }
[IO.File]::WriteAllText((Join-Path $env:WGSEXTRACT_GUI_USERS_WORKSPACE "cleanup-ran"), "cleanup")
`,
		"manifest.json":        manifest,
		"scripts/setup.sh":     "#!/bin/sh\nset -eu\nprintf setup > \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE/setup-ran\"\n",
		"scripts/uninstall.sh": "#!/bin/sh\nset -eu\ntest -f \"$WGSEXTRACT_GUI_BUNDLE_WORKSPACE/setup-ran\"\nprintf cleanup > \"$WGSEXTRACT_GUI_USERS_WORKSPACE/cleanup-ran\"\n",
	}
	for name, text := range files {
		if err := os.WriteFile(filepath.Join(source, name), []byte(text), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.MkdirAll(appData, 0o755); err != nil {
		t.Fatal(err)
	}
	settings := filepath.Join(appData, "settings.json")
	if err := os.WriteFile(settings, []byte(`{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}`), 0o600); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		done <- runServe([]string{"--host", "127.0.0.1", "--port", "0", "--bundle", source, "--native-jobs", "--workspace-dir", users, "--app-support-dir", appData, "--app-settings-file", settings})
	}()
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}
	var port int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		select {
		case err := <-done:
			t.Fatalf("serve exited before readiness: %v", err)
		default:
		}
		raw, err := os.ReadFile(portFile)
		if err == nil {
			port, _ = strconv.Atoi(strings.TrimSpace(string(raw)))
			if port > 0 {
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("no readiness port")
	}
	post := func(route, body string) string {
		t.Helper()
		req, err := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d%s", port, route), strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("%s: %d %s", route, resp.StatusCode, raw)
		}
		return string(raw)
	}
	stopped := false
	shutdown := func() {
		if stopped {
			return
		}
		stopped = true
		post("/api/shutdown", "{}")
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(5 * time.Second):
			t.Error("server did not stop")
		}
	}
	t.Cleanup(shutdown)

	result := post("/api/setup/stream", `{"setupRevision":0,"automatic":true,"persistResult":true}`)
	if !strings.Contains(result, `"status":"ok"`) {
		t.Fatalf("setup failed: %s", result)
	}
	workspace := filepath.Join(appData, "BundleWorkspaces", "lifecycle-test")
	if raw, err := os.ReadFile(filepath.Join(workspace, ".bundle-workspace")); err != nil || string(raw) != "WGS Extract GUI workspace\n" {
		t.Fatalf("install inventory marker missing: %q %v", raw, err)
	}
	if raw, err := os.ReadFile(filepath.Join(workspace, "setup-ran")); err != nil || string(raw) != "setup" {
		t.Fatalf("setup did not run in managed workspace: %q, %v", raw, err)
	}
	if _, err := os.Stat(filepath.Join(source, "setup-ran")); !os.IsNotExist(err) {
		t.Fatalf("setup modified installed source: %v", err)
	}
	lease, err := jobs.AcquireJobAdmission(false)
	if err != nil {
		t.Fatal(err)
	}
	lease.Release()
	shutdown()
	if t.Failed() {
		t.FailNow()
	}
	if _, err := os.Stat(jobs.UserStateDir()); !os.IsNotExist(err) {
		t.Fatalf("empty job admission directories left after desktop shutdown: %v", err)
	}
	if err := os.WriteFile(filepath.Join(users, "keep.txt"), []byte("user data"), 0o600); err != nil {
		t.Fatal(err)
	}
	resultFile := filepath.Join(root, "uninstall-result.json")
	t.Setenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE", resultFile)
	code, err := runner.RunBundleUninstall(context.Background(), runner.BundleUninstallOptions{AppDataName: "lifecycle-test", BundlePath: source, RemoveAppData: true, Stdout: io.Discard})
	if err != nil || code != 0 {
		t.Fatalf("uninstall: code=%d err=%v", code, err)
	}
	raw, err := os.ReadFile(resultFile)
	if err != nil {
		t.Fatal(err)
	}
	var uninstall runner.BundleUninstallResult
	if err := json.Unmarshal(raw, &uninstall); err != nil {
		t.Fatal(err)
	}
	if uninstall.Status != "ok" || len(uninstall.Results) != 1 || uninstall.Results[0].ID != "cleanup" {
		t.Fatalf("uninstall skipped actual setup: %+v", uninstall)
	}
	for name, want := range map[string]string{"keep.txt": "user data", "cleanup-ran": "cleanup"} {
		raw, err := os.ReadFile(filepath.Join(users, name))
		if err != nil || string(raw) != want {
			t.Fatalf("users file %s: %q %v", name, raw, err)
		}
	}
	if _, err := os.Stat(appData); !os.IsNotExist(err) {
		t.Fatalf("app data remains: %v", err)
	}
}

func TestDesktopJobActivityKeepsReplacement(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HOME", root)
	t.Setenv("USERPROFILE", root)
	t.Setenv("LOCALAPPDATA", filepath.Join(root, "local-data"))
	t.Setenv("XDG_STATE_HOME", "")
	if err := os.MkdirAll(jobs.UserStateDir(), 0700); err != nil {
		t.Fatal(err)
	}
	cleanup := prepareDesktopJobActivity()
	defer cleanup()
	path := jobs.DefaultServerActivityDir()
	if err := os.Rename(path, path+"-old"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatal(err)
	}
	cleanup()
	if _, err := os.Stat(path); err != nil {
		t.Fatalf("replacement directory removed: %v", err)
	}
}
