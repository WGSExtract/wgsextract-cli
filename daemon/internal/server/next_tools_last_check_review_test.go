package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestNextToolsLastCheckSaveBestEffort(t *testing.T) {
	for _, unreadable := range []bool{false, true} {
		name := "directory"
		if unreadable {
			name = "malformed"
		}
		t.Run(name, func(t *testing.T) {
			tmp := t.TempDir()
			settings := filepath.Join(tmp, "settings.json")
			original := []byte("{broken settings with a workspace location")
			if unreadable {
				if err := os.WriteFile(settings, original, 0600); err != nil {
					t.Fatal(err)
				}
			} else if err := os.Mkdir(settings, 0700); err != nil {
				t.Fatal(err)
			}
			srv, err := New(Config{APIToken: testDesktopToken, WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: settings, ToolsInventoryProvider: func(context.Context, bool) (map[string]any, error) {
				return map[string]any{"status": "ok", "tools": []any{}}, nil
			}})
			if err != nil {
				t.Fatal(err)
			}
			defer srv.Close()
			ts := httptest.NewServer(srv.Handler())
			defer ts.Close()
			resp, inventory := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/tools", map[string]any{}, map[string]string{auth.APITokenHeader: testDesktopToken})
			if resp.StatusCode != http.StatusOK || inventory["status"] != "ok" {
				t.Fatalf("settings save failed the programs check: status=%d inventory=%v", resp.StatusCode, inventory)
			}
			if unreadable {
				contents, err := os.ReadFile(settings)
				if err != nil || string(contents) != string(original) {
					t.Fatalf("unreadable settings changed: %q, %v", contents, err)
				}
				renamed, err := filepath.Glob(settings + ".unreadable-*")
				if err != nil || len(renamed) != 0 {
					t.Fatalf("automatic check recovered settings: %v, %v", renamed, err)
				}
			}
		})
	}
}

func TestNextToolsLastCheckSkipsShutdownCancellation(t *testing.T) {
	started := make(chan struct{})
	srv, err := New(Config{WorkspaceDir: t.TempDir(), ToolsInventoryProvider: func(ctx context.Context, _ bool) (map[string]any, error) {
		close(started)
		<-ctx.Done()
		return map[string]any{"status": "check_failed"}, nil
	}})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	checkedAt := "2026-06-01T12:30:00Z"
	if err := srv.rememberToolsCheck(srv.activeWorkspaceDir(), map[string]any{"status": "ok", "checkedAt": checkedAt, "tools": []any{}}); err != nil {
		t.Fatal(err)
	}
	result := make(chan error, 1)
	go func() {
		raw, err := srv.cachedNextTools(context.Background(), false, true)
		if err == nil {
			var inventory map[string]any
			err = json.Unmarshal(raw, &inventory)
			if err == nil && inventory["status"] != "check_failed" {
				t.Errorf("unexpected cancelled result: %v", inventory)
			}
		}
		result <- err
	}()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("probe did not start")
	}
	srv.Close()
	select {
	case err := <-result:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("probe did not finish")
	}
	if saved := srv.lastToolsCheck(); saved["checkedAt"] != checkedAt || saved["status"] != "ok" {
		t.Fatalf("shutdown overwrote last check: %v", saved)
	}
}

func TestNextToolsLastCheckKeepsLaterCompletion(t *testing.T) {
	srv, err := New(Config{WorkspaceDir: t.TempDir(), AppSettingsFilePath: filepath.Join(t.TempDir(), "settings.json")})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	workspace := srv.activeWorkspaceDir()
	later := "2026-06-02T12:30:00.123Z"
	for _, checkedAt := range []string{later, "2026-06-02T12:30:00.122Z"} {
		if err := srv.rememberToolsCheck(workspace, map[string]any{"status": "check_failed", "checkedAt": checkedAt}); err != nil {
			t.Fatal(err)
		}
	}
	if saved := srv.lastToolsCheck(); saved["checkedAt"] != later {
		t.Fatalf("older completion won: %v", saved)
	}
}

func TestNextToolsLastCheckValidatesStoredInventory(t *testing.T) {
	srv, err := New(Config{WorkspaceDir: t.TempDir()})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	for _, tc := range []struct {
		name      string
		inventory map[string]any
		valid     bool
	}{
		{"ok", map[string]any{"status": "ok", "checkedAt": "2026-06-01T12:30:00Z", "tools": []any{}}, true},
		{"runtime unavailable", map[string]any{"status": "runtime_unavailable", "checkedAt": "2026-06-01T12:30:00Z"}, true},
		{"rejected", map[string]any{"status": "check_rejected", "checkedAt": "2026-06-01T12:30:00Z"}, true},
		{"failed", map[string]any{"status": "check_failed", "checkedAt": "2026-06-01T12:30:00Z"}, true},
		{"timed out", map[string]any{"status": "check_timed_out", "checkedAt": "2026-06-01T12:30:00.123Z"}, true},
		{"unknown status", map[string]any{"status": "unknown", "checkedAt": "2026-06-01T12:30:00Z"}, false},
		{"invalid date", map[string]any{"status": "check_failed", "checkedAt": "yesterday"}, false},
		{"missing date", map[string]any{"status": "check_failed"}, false},
		{"missing tools", map[string]any{"status": "ok", "checkedAt": "2026-06-01T12:30:00Z"}, false},
		{"null tools", map[string]any{"status": "ok", "checkedAt": "2026-06-01T12:30:00Z", "tools": nil}, false},
		{"object tools", map[string]any{"status": "ok", "checkedAt": "2026-06-01T12:30:00Z", "tools": map[string]any{}}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := srv.updateAppSettingsMap(func(settings map[string]any) {
				settings["lastToolsCheck"] = map[string]any{"workspace": srv.activeWorkspaceDir(), "inventory": tc.inventory}
			}); err != nil {
				t.Fatal(err)
			}
			if saved := srv.lastToolsCheck(); (saved != nil) != tc.valid {
				t.Fatalf("valid=%v saved=%v", tc.valid, saved)
			}
		})
	}
}
