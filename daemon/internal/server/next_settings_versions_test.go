package server

import (
	"context"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestNextSettingsUsesLocalComponentVersionsWithoutProbing(t *testing.T) {
	tmp := t.TempDir()
	var calls atomic.Int32
	cfg := Config{APIToken: testDesktopToken, WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: filepath.Join(tmp, "settings.json"), DaemonVersion: "daemon-test-build", ToolsInventoryProvider: func(context.Context, bool) (map[string]any, error) {
		calls.Add(1)
		return map[string]any{"status": "ok", "cliVersion": "0.17.2", "tools": []any{}}, nil
	}}
	srv, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := srv.cachedNextTools(context.Background(), true, false); err != nil {
		t.Fatal(err)
	}
	srv.Close()
	restarted, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.Close()
	ts := httptest.NewServer(restarted.Handler())
	defer ts.Close()
	resp, settings := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK || settings["cliVersion"] != "0.17.2" || settings["daemonVersion"] != "daemon-test-build" || calls.Load() != 1 {
		t.Fatalf("lost local versions or started a probe: status=%d settings=%v calls=%d", resp.StatusCode, settings, calls.Load())
	}
}

func TestNextSettingsOmitsUnknownVersionsWithoutProbing(t *testing.T) {
	tmp := t.TempDir()
	var calls atomic.Int32
	srv, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: filepath.Join(tmp, "settings.json"), ToolsInventoryProvider: func(context.Context, bool) (map[string]any, error) {
		calls.Add(1)
		return map[string]any{"status": "ok", "cliVersion": "0.17.2", "tools": []any{}}, nil
	}})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	resp, settings := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status=%d", resp.StatusCode)
	}
	for _, key := range []string{"appVersion", "daemonVersion", "cliVersion"} {
		if _, ok := settings[key]; ok {
			t.Fatalf("unknown %s was included: %v", key, settings[key])
		}
	}
	if calls.Load() != 0 {
		t.Fatalf("settings started %d probes", calls.Load())
	}
}

func TestNextSettingsDropsCLIHistoryAfterVersionChange(t *testing.T) {
	for _, source := range []string{"app", "bundle"} {
		t.Run(source, func(t *testing.T) {
			tmp := t.TempDir()
			cfg := Config{APIToken: testDesktopToken, AppVersion: "0.17.1", WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: filepath.Join(tmp, "settings.json")}
			open := func(version string) *Server {
				t.Helper()
				if source == "app" {
					cfg.AppVersion = version
				}
				srv, err := New(cfg)
				if err != nil {
					t.Fatal(err)
				}
				if source == "bundle" {
					srv.bundleMu.Lock()
					srv.manifest = &runner.BundleManifest{Version: version}
					srv.bundleMu.Unlock()
				}
				t.Cleanup(func() { srv.Close() })
				return srv
			}
			readSettings := func(srv *Server) map[string]any {
				t.Helper()
				ts := httptest.NewServer(srv.Handler())
				defer ts.Close()
				_, settings := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/settings", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
				return settings
			}
			srv := open("0.17.2")
			checkedAt := time.Now().UTC().Format(time.RFC3339)
			if err := srv.rememberToolsCheck(cfg.WorkspaceDir, map[string]any{"status": "ok", "checkedAt": checkedAt, "cliVersion": "0.17.2", "tools": []any{}}); err != nil {
				t.Fatal(err)
			}
			srv.Close()
			sameVersion := open("0.17.2")
			if got := readSettings(sameVersion)["cliVersion"]; got != "0.17.2" {
				t.Fatalf("matching version lost CLI after restart: %v", got)
			}
			sameVersion.Close()
			updated := open("0.17.3")
			if got := readSettings(updated)["cliVersion"]; got != nil {
				t.Fatalf("stale CLI version = %v", got)
			}
			if got := updated.lastToolsCheck(); got["checkedAt"] != checkedAt || got["status"] != "ok" {
				t.Fatalf("lost health history: %v", got)
			}
		})
	}
}

func TestNextSettingsDropsUnversionedCLIHistory(t *testing.T) {
	tmp := t.TempDir()
	srv, err := New(Config{APIToken: testDesktopToken, AppVersion: "0.17.2", WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: filepath.Join(tmp, "settings.json")})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if err := srv.updateAppSettingsMap(func(settings map[string]any) {
		settings["lastToolsCheck"] = map[string]any{"workspace": srv.activeWorkspaceDir(), "inventory": map[string]any{"status": "ok", "checkedAt": time.Now().UTC().Format(time.RFC3339), "cliVersion": "0.17.1", "tools": []any{}}}
	}); err != nil {
		t.Fatal(err)
	}
	if got := srv.lastToolsCheck(); got["cliVersion"] != nil || got["status"] != "ok" {
		t.Fatalf("unversioned history not filtered: %v", got)
	}
}

func TestLastToolsCheckDoesNotMutateInMemoryHistory(t *testing.T) {
	srv, err := New(Config{AppVersion: "0.17.3"})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	inventory := map[string]any{"status": "ok", "checkedAt": time.Now().UTC().Format(time.RFC3339), "cliVersion": "0.17.2", "tools": []any{}}
	if err := srv.updateAppSettingsMap(func(settings map[string]any) {
		settings["lastToolsCheck"] = map[string]any{"workspace": srv.activeWorkspaceDir(), "version": "0.17.2", "inventory": inventory}
	}); err != nil {
		t.Fatal(err)
	}
	if got := srv.lastToolsCheck(); got["cliVersion"] != nil {
		t.Fatalf("stale CLI version = %v", got)
	}
	if inventory["cliVersion"] != "0.17.2" {
		t.Fatalf("read mutated saved history: %v", inventory)
	}
}
