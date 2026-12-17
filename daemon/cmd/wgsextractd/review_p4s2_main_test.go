package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
)

func TestCLIOnlyRejectsNonLoopbackHost(t *testing.T) {
	err := runServe([]string{
		"--cli-only",
		"--host", "0.0.0.0",
		"--port", "0",
	})
	if err == nil || !strings.Contains(err.Error(), "loopback") {
		t.Fatalf("expected loopback error for --cli-only --host 0.0.0.0, got %v", err)
	}
}

func TestMultiStringFlagPreservesExactWhitespace(t *testing.T) {
	var flags multiStringFlag
	if err := flags.Set("/tmp/data "); err != nil {
		t.Fatal(err)
	}
	if len(flags) != 1 || flags[0] != "/tmp/data " {
		t.Fatalf("flags = %q, want [\"/tmp/data \"]", flags)
	}
	if err := flags.Set(""); err == nil {
		t.Fatal("expected error for empty path flag")
	}
}

func TestDesktopAppSettingsAndWorkspacePersistAcrossRestart(t *testing.T) {
	tmp := t.TempDir()
	settingsFile := filepath.Join(tmp, "app-support", "settings.json")
	movedWS := filepath.Join(tmp, "moved-workspace")
	if err := os.MkdirAll(movedWS, 0o755); err != nil {
		t.Fatal(err)
	}
	token, err := auth.GenerateAPIToken()
	if err != nil {
		t.Fatal(err)
	}

	// First server instance saves network consent.
	srv1, err := server.New(server.Config{
		APIToken:            token,
		WorkspaceDir:        movedWS,
		AppSupportDir:       filepath.Dir(settingsFile),
		AppSettingsFilePath: settingsFile,
	})
	if err != nil {
		t.Fatal(err)
	}
	ts1 := httptest.NewServer(srv1.Handler())
	var port1 int
	_, _ = http.Get(ts1.URL + "/healthz")
	if idx := strings.LastIndex(ts1.URL, ":"); idx >= 0 {
		for _, ch := range ts1.URL[idx+1:] {
			port1 = port1*10 + int(ch-'0')
		}
	}
	srv1.SetListenPort(port1)

	req, _ := http.NewRequest(
		http.MethodPost,
		ts1.URL+"/api/network-settings",
		strings.NewReader(`{"consent":"accepted","mode":"low"}`),
	)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set(auth.APITokenHeader, token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/network-settings = %d, want 200", resp.StatusCode)
	}
	ts1.Close()
	_ = srv1.Close()

	// Verify settings.json was written to disk.
	raw, err := os.ReadFile(settingsFile)
	if err != nil {
		t.Fatalf("expected persisted settings file at %s: %v", settingsFile, err)
	}
	var saved map[string]any
	if err := json.Unmarshal(raw, &saved); err != nil {
		t.Fatal(err)
	}
	if saved["networkConsent"] != "accepted" || saved["networkMode"] != "low" {
		t.Fatalf("unexpected persisted settings: %+v", saved)
	}

	// Second server instance (simulating Tauri restart with the same --app-settings-file & --workspace-dir).
	srv2, err := server.New(server.Config{
		APIToken:            token,
		WorkspaceDir:        movedWS,
		AppSupportDir:       filepath.Dir(settingsFile),
		AppSettingsFilePath: settingsFile,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = srv2.Close() }()
	ts2 := httptest.NewServer(srv2.Handler())
	defer ts2.Close()
	var port2 int
	if idx := strings.LastIndex(ts2.URL, ":"); idx >= 0 {
		for _, ch := range ts2.URL[idx+1:] {
			port2 = port2*10 + int(ch-'0')
		}
	}
	srv2.SetListenPort(port2)

	if srv2.ActiveWorkspaceDir() != movedWS {
		t.Fatalf("ActiveWorkspaceDir = %q, want %q", srv2.ActiveWorkspaceDir(), movedWS)
	}
	getReq, _ := http.NewRequest(http.MethodGet, ts2.URL+"/api/network-settings", nil)
	getReq.Header.Set(auth.APITokenHeader, token)
	getResp, err := http.DefaultClient.Do(getReq)
	if err != nil {
		t.Fatal(err)
	}
	var loaded map[string]any
	if err := json.NewDecoder(getResp.Body).Decode(&loaded); err != nil {
		t.Fatal(err)
	}
	getResp.Body.Close()
	if getResp.StatusCode != http.StatusOK {
		t.Fatalf("GET /api/network-settings after restart = %d, want 200", getResp.StatusCode)
	}
	if loaded["consent"] != "accepted" || loaded["mode"] != "low" {
		t.Fatalf("network settings lost across restart: %+v", loaded)
	}
}
