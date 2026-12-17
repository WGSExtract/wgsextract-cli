package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestAutoRunSetupManifestAndNextSettings(t *testing.T) {
	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	appSupportDir := t.TempDir()
	writeTestWGSExtractBundle(t, bundleDir, "")

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		AppSupportDir:       appSupportDir,
		AppSettingsFilePath: filepath.Join(appSupportDir, "settings.json"),
		ListenPort:          48201,
		APIToken:            "tok-autorun",
	})
	handler := srv.Handler()

	readFlags := func(t *testing.T) (manifestFlag any, manifestPresent bool, nextFlag any, nextPresent bool) {
		t.Helper()
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-autorun"))
		if rec.Code != http.StatusOK {
			t.Fatalf("GET /api/manifest status = %d, body=%s", rec.Code, rec.Body.String())
		}
		var man map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &man); err != nil {
			t.Fatalf("decode /api/manifest: %v", err)
		}
		manifestFlag, manifestPresent = man["autoRunSetup"]

		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/settings", strings.NewReader("{}"))
		req.Host = "127.0.0.1:48201"
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set(auth.APITokenHeader, "tok-autorun")
		req.Header.Set("Content-Type", "application/json")
		rec = httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("POST /api/next/settings status = %d, body=%s", rec.Code, rec.Body.String())
		}
		var ns map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &ns); err != nil {
			t.Fatalf("decode /api/next/settings: %v", err)
		}
		nextFlag, nextPresent = ns["autoRunSetup"]
		return
	}

	for _, falsy := range []string{"", "0", "false", "no", "off", "random"} {
		t.Setenv("WGSEXTRACT_GUI_AUTO_RUN_SETUP", falsy)
		_, manOK, _, nextOK := readFlags(t)
		if manOK || nextOK {
			t.Fatalf("env=%q: expected autoRunSetup omitted, got manifestPresent=%v nextPresent=%v", falsy, manOK, nextOK)
		}
	}

	for _, truthy := range []string{"1", "true", "TRUE", "yes", "On", "  1  "} {
		t.Setenv("WGSEXTRACT_GUI_AUTO_RUN_SETUP", truthy)
		manVal, manOK, nextVal, nextOK := readFlags(t)
		if !manOK || manVal != true {
			t.Fatalf("env=%q: expected /api/manifest autoRunSetup=true, got present=%v val=%v", truthy, manOK, manVal)
		}
		if !nextOK || nextVal != true {
			t.Fatalf("env=%q: expected /api/next/settings autoRunSetup=true, got present=%v val=%v", truthy, nextOK, nextVal)
		}
	}
}

func TestSetupEventsLogWritesNDJSONForSetupAndUninstall(t *testing.T) {
	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	appSupportDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}

	if runtime.GOOS == "windows" {
		if err := os.WriteFile(filepath.Join(scriptsDir, "setup.ps1"), []byte("Write-Output 'setup-line-1'\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(scriptsDir, "uninstall.ps1"), []byte("Write-Output 'uninstall-line-1'\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	} else {
		if err := os.WriteFile(filepath.Join(scriptsDir, "setup.sh"), []byte("#!/bin/sh\necho setup-line-1\n"), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(scriptsDir, "uninstall.sh"), []byte("#!/bin/sh\necho uninstall-line-1\n"), 0o755); err != nil {
			t.Fatal(err)
		}
	}

	setupScript := "scripts/setup.sh"
	uninstallScript := "scripts/uninstall.sh"
	if runtime.GOOS == "windows" {
		setupScript = "scripts/setup.ps1"
		uninstallScript = "scripts/uninstall.ps1"
	}
	manifest := map[string]any{
		"id":          "wgs-extract",
		"displayName": "WGS Extract",
		"setup": map[string]any{
			"steps": []any{
				map[string]any{
					"id":    "step-1",
					"kind":  "setupScript",
					"label": "Install runtime",
					"value": setupScript,
				},
			},
		},
		"uninstall": map[string]any{
			"steps": []any{
				map[string]any{
					"id":    "cleanup-1",
					"kind":  "setupScript",
					"label": "Cleanup runtime",
					"value": uninstallScript,
				},
			},
		},
		"pages": []any{
			map[string]any{"id": "main", "title": "Main", "sections": []any{}},
		},
	}
	rawManifest, _ := json.Marshal(manifest)
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), rawManifest, 0o644); err != nil {
		t.Fatal(err)
	}
	settingsPath := filepath.Join(appSupportDir, "settings.json")
	if err := os.WriteFile(settingsPath, []byte(`{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}`), 0o600); err != nil {
		t.Fatal(err)
	}

	// Pre-populate stale content in a nested directory to verify parent creation & one-time truncation.
	logPath := filepath.Join(t.TempDir(), "nested", "logs", "installed-setup.ndjson")
	if err := os.MkdirAll(filepath.Dir(logPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(logPath, []byte("{\"stale\":true}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("WGSEXTRACT_GUI_SETUP_EVENTS_LOG", logPath)

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:          bundleDir,
		WorkspaceDir:        wsDir,
		AppSupportDir:       appSupportDir,
		AppSettingsFilePath: settingsPath,
		ListenPort:          48201,
		APIToken:            "tok-events",
	})
	handler := srv.Handler()

	// 1. Run POST /api/setup/stream with automatic=true.
	setupBody := bytes.NewBufferString(`{"setupRevision":0,"automatic":true,"persistResult":true}`)
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", setupBody)
	req.Host = "127.0.0.1:48201"
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(auth.APITokenHeader, "tok-events")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/setup/stream status=%d body=%s", rec.Code, rec.Body.String())
	}

	rawLog, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read setup event log: %v", err)
	}
	if strings.Contains(string(rawLog), `"stale":true`) {
		t.Fatalf("expected setup event log to be truncated on first write, got:\n%s", string(rawLog))
	}
	lines := strings.Split(strings.TrimSpace(string(rawLog)), "\n")
	var types []string
	var sawOutput bool
	var completeStatus string
	for _, line := range lines {
		var ev map[string]any
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("invalid NDJSON line %q: %v", line, err)
		}
		typ, _ := ev["type"].(string)
		types = append(types, typ)
		if typ == "output" {
			if txt, _ := ev["text"].(string); strings.Contains(txt, "setup-line-1") {
				sawOutput = true
			}
		}
		if typ == "complete" {
			res, _ := ev["result"].(map[string]any)
			completeStatus, _ = res["status"].(string)
		}
	}
	if !sawOutput || completeStatus != "ok" {
		t.Fatalf("unexpected setup log events (sawOutput=%v completeStatus=%q types=%v):\n%s", sawOutput, completeStatus, types, string(rawLog))
	}
	if len(types) < 3 || types[0] != "step-start" || types[len(types)-1] != "complete" {
		t.Fatalf("unexpected setup event sequence: %v", types)
	}

	// 2. Run POST /api/uninstall/stream — appends to the already-initialized log without re-truncating.
	unReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/uninstall/stream", strings.NewReader(`{"locale":""}`))
	unReq.Host = "127.0.0.1:48201"
	unReq.RemoteAddr = "127.0.0.1:54321"
	unReq.Header.Set(auth.APITokenHeader, "tok-events")
	unReq.Header.Set("Content-Type", "application/json")
	unRec := httptest.NewRecorder()
	handler.ServeHTTP(unRec, unReq)
	if unRec.Code != http.StatusOK {
		t.Fatalf("POST /api/uninstall/stream status=%d body=%s", unRec.Code, unRec.Body.String())
	}
	if !strings.Contains(unRec.Body.String(), `"type":"complete"`) || !strings.Contains(unRec.Body.String(), `"status":"ok"`) {
		t.Fatalf("unexpected /api/uninstall/stream body: %s", unRec.Body.String())
	}

	afterLog, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(afterLog), "setup-line-1") || !strings.Contains(string(afterLog), "uninstall-line-1") {
		t.Fatalf("expected setup event log to retain setup events and append uninstall events, got:\n%s", string(afterLog))
	}
}

func TestStaleInstalledRuntimeClearsReadyAndSetupRun(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	appSupportDir := t.TempDir()

	scriptsDir := filepath.Join(bundleDir, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(scriptsDir, "release-tag.txt"), []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	manifest := map[string]any{
		"id":          "wgs-extract",
		"displayName": "WGS Extract",
		"setup": map[string]any{
			"steps": []any{
				map[string]any{
					"id":                   "install-wgsextract",
					"kind":                 "setupScript",
					"label":                "Install CLI",
					"value":                "scripts/setup.sh",
					"toolVersionFile":      "scripts/release-tag.txt",
					"installedVersionFile": "{{appData}}/runtime/wgsextract-cli/app/.wgsextract-release-tag",
				},
			},
		},
		"pages": []any{
			map[string]any{"id": "main", "title": "Main", "sections": []any{}},
		},
	}
	rawManifest, _ := json.Marshal(manifest)
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), rawManifest, 0o644); err != nil {
		t.Fatal(err)
	}

	// Simulate an older 0.14 installed runtime inside appSupportDir with a previously saved ok setupRun.
	appDir := filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
	var pyPath string
	if runtime.GOOS == "windows" {
		pyDir := filepath.Join(appDir, ".pixi", "envs", "default")
		if err := os.MkdirAll(filepath.Join(pyDir, "conda-meta"), 0o755); err != nil {
			t.Fatal(err)
		}
		pyPath = filepath.Join(pyDir, "python.exe")
	} else {
		pyDir := filepath.Join(appDir, ".pixi", "envs", "default", "bin")
		if err := os.MkdirAll(pyDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Join(appDir, ".pixi", "envs", "default", "conda-meta"), 0o755); err != nil {
			t.Fatal(err)
		}
		pyPath = filepath.Join(pyDir, "python")
	}
	if err := os.WriteFile(pyPath, []byte("#!/bin/sh\nexit 0\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appDir, ".pixi", "envs", "default", "conda-meta", "pixi"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appDir, ".wgsextract-release-tag"), []byte("v0.14.2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "state.json"), []byte(`{"setupRun":{"status":"ok","results":[]}}`), 0o600); err != nil {
		t.Fatal(err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:    bundleDir,
		WorkspaceDir:  wsDir,
		AppSupportDir: appSupportDir,
		ListenPort:    48201,
		APIToken:      "tok-stale",
	})
	handler := srv.Handler()

	// 1. Stale v0.14.2 runtime -> cliRuntimeReady=false and stale setupRun cleared!
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-stale"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status=%d body=%s", rec.Code, rec.Body.String())
	}
	var manResp manifestSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &manResp); err != nil {
		t.Fatal(err)
	}
	if manResp.CLIRuntimeReady {
		t.Fatalf("expected cliRuntimeReady=false for stale v0.14.2 runtime")
	}
	if manResp.BundleState.SetupRun != nil {
		t.Fatalf("expected stale setupRun to be cleared, got %+v", manResp.BundleState.SetupRun)
	}

	// POST /api/next/setup also reports cliRuntimeReady=false and empty lastRun.
	nsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader("{}"))
	nsReq.Host = "127.0.0.1:48201"
	nsReq.RemoteAddr = "127.0.0.1:54321"
	nsReq.Header.Set(auth.APITokenHeader, "tok-stale")
	nsReq.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, nsReq)
	var nsResp nextSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &nsResp); err != nil {
		t.Fatal(err)
	}
	if nsResp.CLIRuntimeReady || nsResp.LastRun != "" {
		t.Fatalf("expected stale /api/next/setup ready=false lastRun='', got %+v", nsResp)
	}

	// 2. Once runtime is upgraded to v0.17.0, cliRuntimeReady becomes true!
	if err := os.WriteFile(filepath.Join(appDir, ".wgsextract-release-tag"), []byte("v0.17.0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-stale"))
	if err := json.Unmarshal(rec.Body.Bytes(), &manResp); err != nil {
		t.Fatal(err)
	}
	if !manResp.CLIRuntimeReady {
		t.Fatalf("expected cliRuntimeReady=true once installed version matches v0.17.0")
	}
}
