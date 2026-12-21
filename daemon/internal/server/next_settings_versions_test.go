package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"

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
