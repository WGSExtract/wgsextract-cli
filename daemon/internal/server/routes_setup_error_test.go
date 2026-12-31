package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestSetupStreamPersistsFailureMessageForStatusCard(t *testing.T) {
	root := t.TempDir()
	bundle := filepath.Join(root, "bundle")
	workspace := filepath.Join(root, "workspace")
	support := filepath.Join(root, "support")
	for _, dir := range []string{bundle, workspace, support} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	var stepValue string
	if runtime.GOOS == "windows" {
		stepValue = "scripts/check-preinstalled-pixi.sh"
		scriptPath := filepath.Join(bundle, "scripts", "windows", "check-preinstalled-pixi.ps1")
		if err := os.MkdirAll(filepath.Dir(scriptPath), 0o755); err != nil {
			t.Fatal(err)
		}
		script := "[Console]::Error.WriteLine(\"ERROR: Pixi >=0.82.0 is required; found pixi 0.69.0 at C:\\Tools\\pixi.exe. Update that Pixi installation (for example with 'pixi self-update'), then rerun setup. Your Pixi installation was not changed.\")\nexit 1\n"
		if err := os.WriteFile(scriptPath, []byte(script), 0o600); err != nil {
			t.Fatal(err)
		}
	} else {
		stepValue = "scripts/check-preinstalled-pixi.sh"
		scriptPath := filepath.Join(bundle, "scripts", "posix", "check-preinstalled-pixi.sh")
		if err := os.MkdirAll(filepath.Dir(scriptPath), 0o755); err != nil {
			t.Fatal(err)
		}
		script := "#!/bin/sh\nprintf \"Error: Pixi >=0.82.0 is required; found pixi 0.69.0 at /usr/local/bin/pixi. Update that Pixi installation (for example with '/usr/local/bin/pixi self-update'), then rerun setup. Your Pixi installation was not changed.\\n\" >&2\nexit 1\n"
		if err := os.WriteFile(scriptPath, []byte(script), 0o700); err != nil {
			t.Fatal(err)
		}
	}

	manifest := map[string]any{
		"id":          "wgs-extract",
		"displayName": "WGS Extract",
		"setup": map[string]any{
			"steps": []runner.SetupStep{
				{ID: "pixi", Kind: "setupScript", Label: "Check Pixi", Value: stepValue},
			},
		},
		"pages": []any{map[string]any{"id": "main", "title": "Main", "sections": []any{}}},
	}
	raw, _ := json.Marshal(manifest)
	if err := os.WriteFile(filepath.Join(bundle, "manifest.json"), raw, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(
		filepath.Join(support, "settings.json"),
		[]byte(`{"networkConsent":"accepted","networkMode":"full","checkForUpdatesAtLaunch":false}`),
		0o600,
	); err != nil {
		t.Fatal(err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:          bundle,
		WorkspaceDir:        workspace,
		AppSupportDir:       support,
		AppSettingsFilePath: filepath.Join(support, "settings.json"),
		ListenPort:          48201,
		APIToken:            "tok-setup-err",
	})

	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/setup/stream", strings.NewReader(`{"persistResult":true}`))
	req.Host = "127.0.0.1:48201"
	req.RemoteAddr = "127.0.0.1:54321"
	req.Header.Set(auth.APITokenHeader, "tok-setup-err")
	req.Header.Set("Content-Type", "application/json")
	srv.Handler().ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /api/setup/stream HTTP %d: %s", rec.Code, rec.Body.String())
	}

	var complete runner.SetupSummary
	for _, line := range strings.Split(strings.TrimSpace(rec.Body.String()), "\n") {
		var ev struct {
			Type   string          `json:"type"`
			Result json.RawMessage `json:"result"`
		}
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatal(err)
		}
		if ev.Type == "complete" {
			if err := json.Unmarshal(ev.Result, &complete); err != nil {
				t.Fatal(err)
			}
		}
	}
	if complete.Status != "failed" || !strings.Contains(complete.Error, "Pixi >=0.82.0 is required") || !strings.Contains(complete.Error, "self-update") {
		t.Fatalf("unexpected complete event: %+v", complete)
	}

	nsRec := httptest.NewRecorder()
	nsReq := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader("{}"))
	nsReq.Host = "127.0.0.1:48201"
	nsReq.RemoteAddr = "127.0.0.1:54321"
	nsReq.Header.Set(auth.APITokenHeader, "tok-setup-err")
	nsReq.Header.Set("Content-Type", "application/json")
	srv.Handler().ServeHTTP(nsRec, nsReq)
	if nsRec.Code != http.StatusOK {
		t.Fatalf("POST /api/next/setup HTTP %d: %s", nsRec.Code, nsRec.Body.String())
	}
	var nextResp struct {
		LastRun      string `json:"lastRun"`
		LastRunError string `json:"lastRunError"`
	}
	if err := json.Unmarshal(nsRec.Body.Bytes(), &nextResp); err != nil {
		t.Fatal(err)
	}
	if nextResp.LastRun != "failed" || !strings.Contains(nextResp.LastRunError, "self-update") {
		t.Fatalf("expected persisted lastRunError in /api/next/setup, got %+v", nextResp)
	}

	// Simulate stale managed activation (wgsextract-activation.json pointing at an
	// unexpected env so cliRuntimeErrorForManifest returns setup_required) and
	// verify a failed setupRun is preserved across reloads.
	t.Setenv("WGSEXTRACT_APP_DIR", "")
	appDir := filepath.Join(support, "runtime", "wgsextract-cli", "app")
	devPrefix := filepath.Join(appDir, ".pixi", "envs", "dev")
	if err := os.MkdirAll(filepath.Join(devPrefix, "bin"), 0o755); err != nil {
		t.Fatal(err)
	}
	pyStub := filepath.Join(devPrefix, "bin", "python")
	if runtime.GOOS == "windows" {
		pyStub = filepath.Join(devPrefix, "python.exe")
	}
	if err := os.WriteFile(pyStub, []byte("must not execute"), 0o755); err != nil {
		t.Fatal(err)
	}
	actRaw, _ := json.Marshal(map[string]any{"prefix": devPrefix})
	if err := os.WriteFile(filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), actRaw, 0o600); err != nil {
		t.Fatal(err)
	}
	srv.invalidateCLIRuntimeProbeCache()

	nsRec2 := httptest.NewRecorder()
	nsReq2 := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:48201/api/next/setup", strings.NewReader("{}"))
	nsReq2.Host = "127.0.0.1:48201"
	nsReq2.RemoteAddr = "127.0.0.1:54321"
	nsReq2.Header.Set(auth.APITokenHeader, "tok-setup-err")
	nsReq2.Header.Set("Content-Type", "application/json")
	srv.Handler().ServeHTTP(nsRec2, nsReq2)
	if nsRec2.Code != http.StatusOK {
		t.Fatalf("POST /api/next/setup (stale activation) HTTP %d: %s", nsRec2.Code, nsRec2.Body.String())
	}
	var nextResp2 struct {
		LastRun             string `json:"lastRun"`
		LastRunError        string `json:"lastRunError"`
		CLIRuntimeErrorCode string `json:"cliRuntimeErrorCode"`
	}
	if err := json.Unmarshal(nsRec2.Body.Bytes(), &nextResp2); err != nil {
		t.Fatal(err)
	}
	if nextResp2.CLIRuntimeErrorCode == "" {
		t.Fatalf("expected non-empty cliRuntimeErrorCode for stale managed runtime, got %+v", nextResp2)
	}
	if nextResp2.LastRun != "failed" || !strings.Contains(nextResp2.LastRunError, "self-update") {
		t.Fatalf("stale activation cleared failed setupRun on reload: %+v", nextResp2)
	}
}
