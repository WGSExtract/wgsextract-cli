package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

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

	allLines := strings.Split(strings.TrimSpace(string(afterLog)), "\n")
	if len(allLines) <= len(lines) {
		t.Fatalf("expected uninstall events to be appended to log (before=%d, after=%d)", len(lines), len(allLines))
	}
	uninstallLines := allLines[len(lines):]
	var (
		uninstallTypes    []string
		sawUninstallOut   bool
		uninstallComplete map[string]any
	)
	for _, line := range uninstallLines {
		var ev map[string]any
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("invalid uninstall NDJSON line %q: %v", line, err)
		}
		typ, _ := ev["type"].(string)
		uninstallTypes = append(uninstallTypes, typ)
		if typ == "output" {
			if txt, _ := ev["text"].(string); strings.Contains(txt, "uninstall-line-1") {
				sawUninstallOut = true
			}
		}
		if typ == "complete" {
			uninstallComplete, _ = ev["result"].(map[string]any)
		}
	}
	if !sawUninstallOut || len(uninstallTypes) < 3 || uninstallTypes[0] != "step-start" || uninstallTypes[len(uninstallTypes)-1] != "complete" {
		t.Fatalf("unexpected uninstall NDJSON event sequence (sawOut=%v types=%v):\n%s", sawUninstallOut, uninstallTypes, string(afterLog))
	}
	if uninstallComplete == nil || uninstallComplete["status"] != "ok" {
		t.Fatalf("expected uninstall complete.result.status=ok, got %#v", uninstallComplete)
	}
	uninstallResults, _ := uninstallComplete["results"].([]any)
	if len(uninstallResults) != 1 {
		t.Fatalf("expected 1 uninstall step result in complete.result.results, got %#v", uninstallComplete["results"])
	}
	firstRes, _ := uninstallResults[0].(map[string]any)
	if firstRes["id"] != "cleanup-1" || firstRes["status"] != "ok" {
		t.Fatalf("unexpected uninstall step result: %#v", firstRes)
	}
}

func TestSetupEventsLogWritesTerminalFailureEvent(t *testing.T) {
	t.Run("failing step script records terminal failed complete result", func(t *testing.T) {
		bundleDir := t.TempDir()
		wsDir := t.TempDir()
		appSupportDir := t.TempDir()
		scriptsDir := filepath.Join(bundleDir, "scripts")
		if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
			t.Fatal(err)
		}

		failScript := "scripts/fail.sh"
		if runtime.GOOS == "windows" {
			failScript = "scripts/fail.ps1"
			if err := os.WriteFile(filepath.Join(scriptsDir, "fail.ps1"), []byte("Write-Error 'boom'\nexit 7\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		} else {
			if err := os.WriteFile(filepath.Join(scriptsDir, "fail.sh"), []byte("#!/bin/sh\necho boom >&2\nexit 7\n"), 0o755); err != nil {
				t.Fatal(err)
			}
		}

		manifest := map[string]any{
			"id":          "wgs-extract",
			"displayName": "WGS Extract",
			"setup": map[string]any{
				"steps": []any{
					map[string]any{
						"id":    "fail-step",
						"kind":  "setupScript",
						"label": "Failing step",
						"value": failScript,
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
		logPath := filepath.Join(t.TempDir(), "failed-step.ndjson")
		t.Setenv("WGSEXTRACT_GUI_SETUP_EVENTS_LOG", logPath)

		srv := newBundleAssetTestServer(t, Config{
			BundleRoot:          bundleDir,
			WorkspaceDir:        wsDir,
			AppSupportDir:       appSupportDir,
			AppSettingsFilePath: settingsPath,
			ListenPort:          48201,
			APIToken:            "tok-fail-step",
		})
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(`{"setupRevision":0,"automatic":true,"persistResult":false}`))
		req.Host = "127.0.0.1:48201"
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set(auth.APITokenHeader, "tok-fail-step")
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("POST /api/setup/stream status=%d body=%s", rec.Code, rec.Body.String())
		}

		rawLog, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatalf("read failed step log: %v", err)
		}
		lines := strings.Split(strings.TrimSpace(string(rawLog)), "\n")
		var last map[string]any
		if err := json.Unmarshal([]byte(lines[len(lines)-1]), &last); err != nil {
			t.Fatalf("decode last NDJSON line: %v", err)
		}
		if last["type"] != "complete" {
			t.Fatalf("expected terminal complete event, got %#v", last)
		}
		res, _ := last["result"].(map[string]any)
		if res["status"] != "failed" {
			t.Fatalf("expected complete.result.status=failed, got %#v", res)
		}
	})

	t.Run("runner execution error writes terminal failure complete event with error message", func(t *testing.T) {
		bundleDir := t.TempDir()
		wsDir := t.TempDir()
		appSupportDir := t.TempDir()
		manifest := map[string]any{
			"id":          "wgs-extract",
			"displayName": "WGS Extract",
			"setup": map[string]any{
				"steps": []any{
					map[string]any{
						"id":    "broken-step",
						"kind":  "unsupportedKind",
						"label": "Broken step",
						"value": "scripts/does-not-exist.sh",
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
		logPath := filepath.Join(t.TempDir(), "runner-error.ndjson")
		t.Setenv("WGSEXTRACT_GUI_SETUP_EVENTS_LOG", logPath)

		srv := newBundleAssetTestServer(t, Config{
			BundleRoot:          bundleDir,
			WorkspaceDir:        wsDir,
			AppSupportDir:       appSupportDir,
			AppSettingsFilePath: settingsPath,
			ListenPort:          48201,
			APIToken:            "tok-fail-runner",
		})
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(`{"setupRevision":0,"automatic":true,"persistResult":false}`))
		req.Host = "127.0.0.1:48201"
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set(auth.APITokenHeader, "tok-fail-runner")
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("POST /api/setup/stream status=%d body=%s", rec.Code, rec.Body.String())
		}

		rawLog, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatalf("read runner error log: %v", err)
		}
		lines := strings.Split(strings.TrimSpace(string(rawLog)), "\n")
		if len(lines) == 0 {
			t.Fatalf("expected terminal failure event in NDJSON log")
		}
		var terminal map[string]any
		if err := json.Unmarshal([]byte(lines[len(lines)-1]), &terminal); err != nil {
			t.Fatalf("decode terminal failure line: %v", err)
		}
		if terminal["type"] != "complete" {
			t.Fatalf("expected type=complete, got %#v", terminal)
		}
		res, _ := terminal["result"].(map[string]any)
		if res["status"] != "failed" {
			t.Fatalf("expected status=failed, got %#v", res)
		}
		errMsg, _ := res["error"].(string)
		if strings.TrimSpace(errMsg) == "" {
			t.Fatalf("expected non-empty error message in terminal failure result, got %#v", res)
		}
	})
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

	// #3017: the same status drives a cross-window notice, without disabling
	// read-only use of an older installed runtime.
	snap, herr := srv.snapshotBundleForRequest(context.Background(), nil)
	if herr != nil {
		t.Fatal(herr)
	}
	if !srv.detectWorkingCLIRuntime(context.Background()).Ready {
		t.Fatal("older runtime must remain usable for existing read-only operations")
	}
	if herr := srv.requireCurrentCLI(context.Background(), snap); herr == nil || herr.Code != "setup_required" {
		t.Fatalf("new download commands must request Setup, got %v", herr)
	}
	checkNoticeStatus := func(running, managed bool) {
		t.Helper()
		rec := httptest.NewRecorder()
		request := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader(`{"metadataOnly":true}`))
		request.Host = "127.0.0.1:48201"
		request.RemoteAddr = "127.0.0.1:54321"
		request.Header.Set(auth.APITokenHeader, "tok-stale")
		request.Header.Set("Content-Type", "application/json")
		handler.ServeHTTP(rec, request)
		var status map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &status); err != nil {
			t.Fatal(err)
		}
		if rec.Code != http.StatusOK || status["running"] != running || status["cliRuntimeManaged"] != managed {
			t.Fatalf("unexpected Setup notice status: %d %s", rec.Code, rec.Body.String())
		}
	}
	checkNoticeStatus(false, true)
	for _, resource := range []string{"gene-map", "dbsnp", "cytobands"} {
		rec := httptest.NewRecorder()
		request := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/viewer/install", strings.NewReader(`{"resource":"`+resource+`"}`))
		request.Host = "127.0.0.1:48201"
		request.RemoteAddr = "127.0.0.1:54321"
		request.Header.Set(auth.APITokenHeader, "tok-stale")
		request.Header.Set("Content-Type", "application/json")
		handler.ServeHTTP(rec, request)
		if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "setup_required") {
			t.Fatalf("%s must request Setup before executing data get: %d %s", resource, rec.Code, rec.Body.String())
		}
	}
	if err := srv.setupLocker.WithLock(bundleDir, func() error {
		checkNoticeStatus(true, true)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	checkNoticeStatus(false, true)
	srv.cfg.PythonExecutable = pyPath
	checkNoticeStatus(false, false)
	srv.cfg.PythonExecutable = ""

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
	if herr := srv.requireCurrentCLI(context.Background(), snap); herr != nil {
		t.Fatalf("updated runtime must allow downloads: %v", herr)
	}
	if err := os.Remove(pyPath); err != nil {
		t.Fatal(err)
	}
	if herr := srv.requireCurrentCLI(context.Background(), snap); herr == nil || herr.Code != "setup_required" {
		t.Fatalf("missing runtime must request Setup, got %v", herr)
	}
}

func TestForgetStaleSetupRunPreservesConcurrentNewerSetupResult(t *testing.T) {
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

	appDir := filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
	if err := os.MkdirAll(appDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appDir, ".wgsextract-release-tag"), []byte("v0.14.2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	statePath := filepath.Join(bundleDir, "state.json")
	if err := os.WriteFile(statePath, []byte(`{"setupRun":{"status":"ok","results":[],"completedAt":"2026-01-01T00:00:00Z"}}`), 0o600); err != nil {
		t.Fatal(err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:    bundleDir,
		WorkspaceDir:  wsDir,
		AppSupportDir: appSupportDir,
		ListenPort:    48201,
		APIToken:      "tok-race",
	})

	// Simulate a newer setup run persisting its result right before forgetStaleSetupRun acquires the lock.
	const newerCompletedAt = "2026-12-17T12:00:00Z"
	hookFired := false
	srv.bundleMu.Lock()
	srv.onBeforeStateWriteAdmit = func() {
		if hookFired {
			return
		}
		hookFired = true
		newer := `{"setupRun":{"status":"ok","results":[{"id":"install-wgsextract","status":"ok"}],"completedAt":"` + newerCompletedAt + `"}}`
		if err := os.WriteFile(statePath, []byte(newer), 0o600); err != nil {
			t.Errorf("write concurrent newer setupRun: %v", err)
		}
	}
	srv.bundleMu.Unlock()

	rec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-race"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status=%d body=%s", rec.Code, rec.Body.String())
	}
	if !hookFired {
		t.Fatalf("expected onBeforeStateWriteAdmit hook to fire during forgetStaleSetupRun")
	}

	// Verify state.json on disk still holds the concurrent newer setupRun (NOT cleared to null).
	rawState, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatalf("read state.json: %v", err)
	}
	var diskState map[string]any
	if err := json.Unmarshal(rawState, &diskState); err != nil {
		t.Fatalf("unmarshal state.json: %v", err)
	}
	diskSetupRun, _ := diskState["setupRun"].(map[string]any)
	if diskSetupRun == nil || diskSetupRun["completedAt"] != newerCompletedAt {
		t.Fatalf("concurrent newer setupRun was overwritten on disk: %s", string(rawState))
	}

	// Verify the HTTP response also reflects the newer setupRun rather than returning stale nil.
	var manResp map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &manResp); err != nil {
		t.Fatalf("decode /api/manifest: %v", err)
	}
	bs, _ := manResp["bundleState"].(map[string]any)
	respSetupRun, _ := bs["setupRun"].(map[string]any)
	if respSetupRun == nil || respSetupRun["completedAt"] != newerCompletedAt {
		t.Fatalf("expected /api/manifest response bundleState.setupRun to reflect newer result, got %#v", bs["setupRun"])
	}
}

func TestForgetStaleSetupRunPreservesFreshStateOnCancelledContext(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")

	newFixture := func(t *testing.T, installedTag string) (bundleDir, wsDir, appSupportDir, statePath string) {
		t.Helper()
		bundleDir = t.TempDir()
		wsDir = t.TempDir()
		appSupportDir = t.TempDir()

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

		appDir := filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
		if err := os.MkdirAll(appDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(appDir, ".wgsextract-release-tag"), []byte(installedTag+"\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		statePath = filepath.Join(bundleDir, "state.json")
		if err := os.WriteFile(statePath, []byte(`{"setupRun":{"status":"ok","results":[],"completedAt":"2026-05-01T00:00:00Z"}}`), 0o600); err != nil {
			t.Fatal(err)
		}
		return
	}

	t.Run("cancelled during dataless probe preserves fresh persisted setupRun on disk", func(t *testing.T) {
		bundleDir, wsDir, appSupportDir, statePath := newFixture(t, "v0.17.0")
		reqCtx, cancelReq := context.WithCancel(context.Background())
		defer cancelReq()

		probedMarker := false
		srv := newBundleAssetTestServer(t, Config{
			BundleRoot:    bundleDir,
			WorkspaceDir:  wsDir,
			AppSupportDir: appSupportDir,
			ListenPort:    48201,
			APIToken:      "tok-cancel-probe",
			IsOnlineOnlyPath: func(c context.Context, p string) (bool, error) {
				if filepath.Base(p) == ".wgsextract-release-tag" {
					probedMarker = true
					cancelReq()
					return false, c.Err()
				}
				return false, nil
			},
		})

		req := desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-cancel-probe").WithContext(reqCtx)
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if !probedMarker {
			t.Fatalf("expected IsOnlineOnlyPath to probe .wgsextract-release-tag")
		}

		rawState, err := os.ReadFile(statePath)
		if err != nil {
			t.Fatalf("read state.json: %v", err)
		}
		var diskState map[string]any
		if err := json.Unmarshal(rawState, &diskState); err != nil {
			t.Fatalf("unmarshal state.json: %v", err)
		}
		diskSetupRun, _ := diskState["setupRun"].(map[string]any)
		if diskSetupRun == nil || diskSetupRun["status"] != "ok" || diskSetupRun["completedAt"] != "2026-05-01T00:00:00Z" {
			t.Fatalf("cancelled probe cleared fresh persisted setupRun on disk: %s", string(rawState))
		}
	})

	t.Run("cancelled before locked verification callback aborts disk mutation", func(t *testing.T) {
		bundleDir, wsDir, appSupportDir, statePath := newFixture(t, "v0.14.2")
		reqCtx, cancelReq := context.WithCancel(context.Background())
		defer cancelReq()

		srv := newBundleAssetTestServer(t, Config{
			BundleRoot:    bundleDir,
			WorkspaceDir:  wsDir,
			AppSupportDir: appSupportDir,
			ListenPort:    48201,
			APIToken:      "tok-cancel-lock",
		})
		hookFired := false
		srv.bundleMu.Lock()
		srv.onBeforeStateWriteAdmit = func() {
			if hookFired {
				return
			}
			hookFired = true
			cancelReq()
		}
		srv.bundleMu.Unlock()

		req := desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-cancel-lock").WithContext(reqCtx)
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, req)
		if !hookFired {
			t.Fatalf("expected onBeforeStateWriteAdmit hook to fire before locked write")
		}

		rawState, err := os.ReadFile(statePath)
		if err != nil {
			t.Fatalf("read state.json: %v", err)
		}
		var diskState map[string]any
		if err := json.Unmarshal(rawState, &diskState); err != nil {
			t.Fatalf("unmarshal state.json: %v", err)
		}
		diskSetupRun, _ := diskState["setupRun"].(map[string]any)
		if diskSetupRun == nil || diskSetupRun["status"] != "ok" || diskSetupRun["completedAt"] != "2026-05-01T00:00:00Z" {
			t.Fatalf("cancelled request mutated persisted setupRun on disk: %s", string(rawState))
		}
	})
}

func TestForgetStaleSetupRunSuppressesStaleResponseOnUnwritableState(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX read-only directory permission test")
	}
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

	appDir := filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
	if err := os.MkdirAll(appDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(appDir, ".wgsextract-release-tag"), []byte("v0.14.2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	statePath := filepath.Join(bundleDir, "state.json")
	if err := os.WriteFile(statePath, []byte(`{"setupRun":{"status":"ok","results":[]}}`), 0o444); err != nil {
		t.Fatal(err)
	}

	// Make bundleDir read-only so atomic state persistence fails with permission denied.
	if err := os.Chmod(bundleDir, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_ = os.Chmod(bundleDir, 0o755)
		_ = os.Chmod(statePath, 0o600)
	})
	probeFile := filepath.Join(bundleDir, ".write-probe")
	if err := os.WriteFile(probeFile, []byte("x"), 0o600); err == nil {
		_ = os.Remove(probeFile)
		t.Skip("directory remained writable after chmod 0555 (e.g. running as root)")
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:    bundleDir,
		WorkspaceDir:  wsDir,
		AppSupportDir: appSupportDir,
		ListenPort:    48201,
		APIToken:      "tok-unwritable",
	})
	handler := srv.Handler()

	// GET /api/manifest must suppress stale setupRun in response even though disk persistence failed.
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, desktopAssetRequest(http.MethodGet, "/api/manifest", 48201, "tok-unwritable"))
	if rec.Code != http.StatusOK {
		t.Fatalf("GET /api/manifest status=%d body=%s", rec.Code, rec.Body.String())
	}
	var manResp manifestSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &manResp); err != nil {
		t.Fatalf("decode /api/manifest: %v", err)
	}
	if manResp.CLIRuntimeReady {
		t.Fatalf("expected cliRuntimeReady=false for stale runtime")
	}
	if manResp.BundleState.SetupRun != nil {
		t.Fatalf("expected stale setupRun suppressed in /api/manifest response on unwritable state file, got %+v", manResp.BundleState.SetupRun)
	}

	// POST /api/next/setup must NOT return lastRun: "ok" alongside cliRuntimeReady: false.
	nsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader("{}"))
	nsReq.Host = "127.0.0.1:48201"
	nsReq.RemoteAddr = "127.0.0.1:54321"
	nsReq.Header.Set(auth.APITokenHeader, "tok-unwritable")
	nsReq.Header.Set("Content-Type", "application/json")
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, nsReq)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/next/setup status=%d body=%s", rec.Code, rec.Body.String())
	}
	var nsResp nextSetupProbeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &nsResp); err != nil {
		t.Fatalf("decode /api/next/setup: %v", err)
	}
	if nsResp.CLIRuntimeReady || nsResp.LastRun != "" {
		t.Fatalf("expected /api/next/setup ready=false and empty lastRun when state file is unwritable, got %+v", nsResp)
	}
}

func TestEventStreamWriterAndUninstallStreamCleanChunkedEOFAndKeepAlive(t *testing.T) {
	t.Run("eventStreamWriter flushes final HTTP/1.1 chunked terminator and preserves keep-alive", func(t *testing.T) {
		ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			sw := newEventStreamWriterWithTimeout(w, r, 2*time.Second)
			sw.Start()
			unbind := sw.BindCancel(r.Context())
			defer func() {
				unbind()
				sw.Close()
			}()
			if err := sw.Emit(map[string]any{"type": "output", "text": "hello\n"}); err != nil {
				t.Errorf("Emit: %v", err)
			}
			if err := sw.EmitTerminal(map[string]any{"type": "complete", "status": "ok"}); err != nil {
				t.Errorf("EmitTerminal: %v", err)
			}
		}))
		defer ts.Close()

		client := &http.Client{
			Transport: &http.Transport{
				MaxIdleConnsPerHost: 1,
				MaxConnsPerHost:     1,
			},
		}
		defer client.CloseIdleConnections()

		for attempt := 1; attempt <= 2; attempt++ {
			var reused bool
			trace := &httptrace.ClientTrace{
				GotConn: func(info httptrace.GotConnInfo) {
					reused = info.Reused
				},
			}
			req, err := http.NewRequestWithContext(httptrace.WithClientTrace(context.Background(), trace), http.MethodPost, ts.URL+"/stream", nil)
			if err != nil {
				t.Fatal(err)
			}
			resp, err := client.Do(req)
			if err != nil {
				t.Fatalf("attempt %d: Do: %v", attempt, err)
			}
			body, readErr := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			if readErr != nil {
				t.Fatalf("attempt %d: ReadAll failed (truncated chunked stream): %v; partial body=%q", attempt, readErr, string(body))
			}
			if resp.StatusCode != http.StatusOK {
				t.Fatalf("attempt %d: status=%d body=%q", attempt, resp.StatusCode, string(body))
			}
			if !strings.Contains(string(body), `"type":"complete"`) || !strings.Contains(string(body), `"status":"ok"`) {
				t.Fatalf("attempt %d: unexpected body=%q", attempt, string(body))
			}
			if attempt == 2 && !reused {
				t.Fatalf("expected second request to reuse keep-alive TCP connection after clean stream Close()")
			}
		}
	})

	t.Run("POST /api/uninstall/stream terminates HTTP/1.1 chunked body cleanly over real TCP and keeps connection reusable", func(t *testing.T) {
		bundleDir := t.TempDir()
		wsDir := t.TempDir()
		appSupportDir := t.TempDir()
		scriptsDir := filepath.Join(bundleDir, "scripts")
		if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
			t.Fatal(err)
		}

		uninstallScript := "scripts/uninstall.sh"
		if runtime.GOOS == "windows" {
			uninstallScript = "scripts/uninstall.ps1"
			if err := os.WriteFile(filepath.Join(scriptsDir, "uninstall.ps1"), []byte("Write-Output 'cleanup-done'\n"), 0o644); err != nil {
				t.Fatal(err)
			}
		} else {
			if err := os.WriteFile(filepath.Join(scriptsDir, "uninstall.sh"), []byte("#!/bin/sh\necho cleanup-done\n"), 0o755); err != nil {
				t.Fatal(err)
			}
		}

		manifest := map[string]any{
			"id":          "wgs-extract",
			"displayName": "WGS Extract",
			"uninstall": map[string]any{
				"steps": []any{
					map[string]any{
						"id":    "cleanup-wgsextract-runtime",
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

		srv := newBundleAssetTestServer(t, Config{
			BundleRoot:          bundleDir,
			WorkspaceDir:        wsDir,
			AppSupportDir:       appSupportDir,
			AppSettingsFilePath: settingsPath,
			APIToken:            "tok-chunked-uninstall",
		})
		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()

		client := &http.Client{
			Transport: &http.Transport{
				MaxIdleConnsPerHost: 1,
				MaxConnsPerHost:     1,
			},
		}
		defer client.CloseIdleConnections()

		// 1. Stream POST /api/uninstall/stream to full io.EOF over real TCP.
		unReq, err := http.NewRequest(http.MethodPost, ts.URL+"/api/uninstall/stream", strings.NewReader(`{"locale":""}`))
		if err != nil {
			t.Fatal(err)
		}
		unReq.Header.Set(auth.APITokenHeader, "tok-chunked-uninstall")
		unReq.Header.Set("Content-Type", "application/json")
		unResp, err := client.Do(unReq)
		if err != nil {
			t.Fatalf("POST /api/uninstall/stream Do: %v", err)
		}
		rawBody, readErr := io.ReadAll(unResp.Body)
		_ = unResp.Body.Close()
		if readErr != nil {
			t.Fatalf("POST /api/uninstall/stream ReadAll failed (premature response end): %v; partial body=%q", readErr, string(rawBody))
		}
		if unResp.StatusCode != http.StatusOK {
			t.Fatalf("POST /api/uninstall/stream status=%d body=%s", unResp.StatusCode, string(rawBody))
		}

		var sawCompleteOK bool
		for _, line := range strings.Split(strings.TrimSpace(string(rawBody)), "\n") {
			var ev map[string]any
			if err := json.Unmarshal([]byte(line), &ev); err != nil {
				t.Fatalf("invalid NDJSON line %q: %v", line, err)
			}
			if ev["type"] == "complete" {
				if res, ok := ev["result"].(map[string]any); ok && res["status"] == "ok" {
					sawCompleteOK = true
				}
			}
		}
		if !sawCompleteOK {
			t.Fatalf("expected complete event with status=ok, got:\n%s", string(rawBody))
		}

		// 2. Follow-up request must cleanly reuse the keep-alive connection with no poisoned write deadline.
		var reused bool
		trace := &httptrace.ClientTrace{
			GotConn: func(info httptrace.GotConnInfo) {
				reused = info.Reused
			},
		}
		manReq, err := http.NewRequestWithContext(httptrace.WithClientTrace(context.Background(), trace), http.MethodGet, ts.URL+"/api/manifest", nil)
		if err != nil {
			t.Fatal(err)
		}
		manReq.Header.Set(auth.APITokenHeader, "tok-chunked-uninstall")
		manResp, err := client.Do(manReq)
		if err != nil {
			t.Fatalf("follow-up GET /api/manifest Do: %v", err)
		}
		manBody, manReadErr := io.ReadAll(manResp.Body)
		_ = manResp.Body.Close()
		if manReadErr != nil {
			t.Fatalf("follow-up GET /api/manifest ReadAll: %v", manReadErr)
		}
		if manResp.StatusCode != http.StatusOK {
			t.Fatalf("follow-up GET /api/manifest status=%d body=%s", manResp.StatusCode, string(manBody))
		}
		if !reused {
			t.Fatalf("expected follow-up GET /api/manifest to reuse keep-alive connection after /api/uninstall/stream")
		}
	})
}

func TestStaleActivationOverridesSavedSetupSuccess(t *testing.T) {
	t.Setenv("WGSEXTRACT_APP_DIR", "")
	bundle, support := t.TempDir(), t.TempDir()
	manifest := `{"id":"wgs-extract","displayName":"WGS Extract","setup":{"steps":[{"id":"install","kind":"setupScript","label":"Install","value":"scripts/setup.sh"}]},"pages":[{"id":"main","title":"Main","sections":[]}]}`
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), []byte(manifest), 0600); err != nil {
		t.Fatal(err)
	}
	saved := []byte(`{"setupRun":{"status":"ok","results":[]}}`)
	if err := os.WriteFile(filepath.Join(bundle, "state.json"), saved, 0600); err != nil {
		t.Fatal(err)
	}
	app := filepath.Join(support, "runtime", "wgsextract-cli", "app")
	for _, name := range []string{"default", "dev"} {
		prefix := filepath.Join(app, ".pixi", "envs", name)
		if err := os.MkdirAll(filepath.Join(prefix, "bin"), 0755); err != nil {
			t.Fatal(err)
		}
		python := filepath.Join(prefix, "bin", "python")
		if runtime.GOOS == "windows" {
			python = filepath.Join(prefix, "python.exe")
		}
		if err := os.WriteFile(python, []byte("must not execute"), 0755); err != nil {
			t.Fatal(err)
		}
	}
	srv := newBundleAssetTestServer(t, Config{BundleRoot: bundle, WorkspaceDir: t.TempDir(), AppSupportDir: support, ListenPort: 48201, APIToken: "tok-stale"})
	for _, name := range []string{"dev", "default"} {
		raw, _ := json.Marshal(map[string]any{"prefix": filepath.Join(app, ".pixi", "envs", name)})
		if err := os.WriteFile(filepath.Join(app, ".pixi", "wgsextract-activation.json"), raw, 0600); err != nil {
			t.Fatal(err)
		}
		for _, route := range []string{"/api/manifest", "/api/next/setup"} {
			req := desktopAssetRequest(http.MethodGet, route, 48201, "tok-stale")
			if route == "/api/next/setup" {
				req.Method = http.MethodPost
				req.Body = io.NopCloser(strings.NewReader("{}"))
				req.Header.Set("Content-Type", "application/json")
			}
			rec := httptest.NewRecorder()
			srv.Handler().ServeHTTP(rec, req)
			var response map[string]any
			if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil {
				t.Fatal(err)
			}
			if rec.Code != 200 {
				t.Fatalf("%s: %s", route, rec.Body.String())
			}
			if name == "dev" {
				if response["cliRuntimeReady"] != false || response["cliRuntimeErrorCode"] != "setup_required" || response["cliRuntimeError"] != "Run Setup again to repair the saved WGS Extract environment." {
					t.Fatalf("%s did not explain required Setup: %s", route, rec.Body.String())
				}
				if route == "/api/manifest" {
					if response["bundleState"].(map[string]any)["setupRun"] != nil {
						t.Fatal("stale saved success shown")
					}
				} else if response["lastRun"] != nil {
					t.Fatal("stale lastRun shown")
				}
			} else if response["cliRuntimeReady"] != true || response["cliRuntimeError"] != nil {
				t.Fatalf("repaired runtime still needs Setup: %s", rec.Body.String())
			}
		}
		after, err := os.ReadFile(filepath.Join(bundle, "state.json"))
		if err != nil || string(after) != string(saved) {
			t.Fatal("read-only activation check changed saved settings")
		}
	}
}
