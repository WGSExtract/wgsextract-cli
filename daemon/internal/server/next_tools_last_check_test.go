package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestNextToolsLastCheckPersistsWithoutProbing(t *testing.T) {
	tmp := t.TempDir()
	var calls atomic.Int32
	var fail atomic.Bool
	cfg := Config{APIToken: testDesktopToken, WorkspaceDir: filepath.Join(tmp, "workspace"), AppSettingsFilePath: filepath.Join(tmp, "settings.json"), ToolsInventoryProvider: func(context.Context, bool) (map[string]any, error) {
		calls.Add(1)
		if fail.Load() {
			return map[string]any{"status": "check_failed"}, nil
		}
		return map[string]any{"status": "ok", "tools": []any{map[string]any{"name": "samtools", "group": "mandatory", "status": "installed", "location": "/private/bin/samtools"}}}, nil
	}}
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}
	open := func() (*Server, *httptest.Server) {
		t.Helper()
		srv, err := New(cfg)
		if err != nil {
			t.Fatal(err)
		}
		ts := httptest.NewServer(srv.Handler())
		t.Cleanup(func() { ts.Close(); srv.Close() })
		return srv, ts
	}
	srv, ts := open()
	resp, initial := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/tools", map[string]any{"cachedOnly": true}, headers)
	if resp.StatusCode != http.StatusOK || initial != nil || calls.Load() != 0 {
		t.Fatalf("read-only request probed or returned an inventory: status=%d inventory=%v calls=%d", resp.StatusCode, initial, calls.Load())
	}
	_, checked := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/api/next/tools", map[string]any{"diagnostics": true}, headers)
	checkedAt, _ := checked["checkedAt"].(string)
	if _, err := time.Parse(time.RFC3339Nano, checkedAt); err != nil {
		t.Fatalf("missing completion time: %v", checked)
	}
	ts.Close()
	srv.Close()
	_, restarted := open()
	_, saved := doJSON(t, restarted.Client(), http.MethodPost, restarted.URL+"/api/next/tools", map[string]any{"cachedOnly": true}, headers)
	if saved["checkedAt"] != checkedAt || saved["status"] != "ok" || calls.Load() != 1 {
		t.Fatalf("lost check after restart: %v calls=%d", saved, calls.Load())
	}
	tool := saved["tools"].([]any)[0].(map[string]any)
	if _, exists := tool["location"]; exists {
		t.Fatalf("persisted diagnostic location: %v", tool)
	}
	fail.Store(true)
	_, failed := doJSON(t, restarted.Client(), http.MethodPost, restarted.URL+"/api/next/tools", map[string]any{"force": true}, headers)
	_, savedFailure := doJSON(t, restarted.Client(), http.MethodPost, restarted.URL+"/api/next/tools", map[string]any{"cachedOnly": true}, headers)
	if savedFailure["status"] != "check_failed" || savedFailure["checkedAt"] != failed["checkedAt"] || calls.Load() != 2 {
		t.Fatalf("last failure not preserved: %v", savedFailure)
	}
	cfg.WorkspaceDir = filepath.Join(tmp, "other-workspace")
	_, other := open()
	_, wrongWorkspace := doJSON(t, other.Client(), http.MethodPost, other.URL+"/api/next/tools", map[string]any{"cachedOnly": true}, headers)
	if wrongWorkspace != nil || calls.Load() != 2 {
		t.Fatalf("returned another workspace's check: %v", wrongWorkspace)
	}
}
