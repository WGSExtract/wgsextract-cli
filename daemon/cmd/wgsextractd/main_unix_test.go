//go:build !windows

package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestManagedJobServerFreshInstallRecoversAfterSetup(t *testing.T) {
	// Fake backend HTTP server that the bundle's job-server script announces once setup completes.
	fakeJobAPI := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer recovered-job-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"jobs":[]}`))
	}))
	defer fakeJobAPI.Close()

	bundleDir := t.TempDir()
	wsDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}

	installedMarker := filepath.Join(bundleDir, ".runtime-installed")
	// Before Setup runs, run-wgsextract.sh exits 1 (matching run-wgsextract-env.sh on a fresh install).
	// After Setup creates installedMarker, run-wgsextract.sh emits --ready-json and stays alive!
	jobScript := filepath.Join(scriptsDir, "run-wgsextract.sh")
	jobBody := fmt.Sprintf(`#!/bin/sh
if [ ! -f %q ]; then
  echo "WGS Extract runtime is not installed." >&2
  exit 1
fi
printf '{"url":"%s/v1","token":"recovered-job-token"}\n'
sleep 30
`, installedMarker, fakeJobAPI.URL)
	if err := os.WriteFile(jobScript, []byte(jobBody), 0o755); err != nil {
		t.Fatal(err)
	}

	setupScript := filepath.Join(scriptsDir, "install-runtime.sh")
	setupBody := fmt.Sprintf("#!/bin/sh\ntouch %q\necho installed\n", installedMarker)
	if err := os.WriteFile(setupScript, []byte(setupBody), 0o755); err != nil {
		t.Fatal(err)
	}

	manifestJSON := `{
		"id": "wgs-extract",
		"setup": {
			"steps": [{
				"id": "install-runtime",
				"kind": "setupScript",
				"label": "Install runtime",
				"value": "scripts/install-runtime.sh"
			}]
		},
		"jobServer": {
			"command": {
				"executable": "{{bundleRoot}}/scripts/run-wgsextract.sh",
				"arguments": ["serve", "--ready-json"]
			},
			"startupTimeoutSeconds": 5
		},
		"pages": []
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(t.TempDir(), "fresh.port")
	appSettings := filepath.Join(t.TempDir(), "app-settings.json")
	apiToken := strings.Repeat("r", 32)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", apiToken)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--bundle", bundleDir,
			"--workspace-dir", wsDir,
			"--app-settings-file", appSettings,
			"--manage-job-server",
		})
	}()

	var port int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		select {
		case err := <-errCh:
			t.Fatalf("runServe exited prematurely on fresh install before Setup: %v", err)
		default:
		}
		if raw, err := os.ReadFile(portFile); err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				port = p
				break
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("timed out waiting for fresh-install desktop HTTP server to start")
	}

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	defer func() {
		req, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader("{}"))
		req.Header.Set(auth.APITokenHeader, apiToken)
		req.Header.Set("Content-Type", "application/json")
		if resp, err := client.Do(req); err == nil {
			resp.Body.Close()
		}
		select {
		case <-errCh:
		case <-time.After(5 * time.Second):
		}
	}()

	// 1. Desktop /api/manifest is available even though managed job server failed initial launch!
	req, _ := http.NewRequest(http.MethodGet, baseURL+"/api/manifest", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("GET /api/manifest: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on /api/manifest on fresh install, got %d", resp.StatusCode)
	}

	// 2. Accept network consent, then run manual Setup (with allowLargeDownload=true under unknown cost).
	consentBody, _ := json.Marshal(map[string]any{"consent": "accepted"})
	req, _ = http.NewRequest(http.MethodPost, baseURL+"/api/network-settings", bytes.NewReader(consentBody))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("save network consent status = %d", resp.StatusCode)
	}

	setupReqBody, _ := json.Marshal(map[string]any{"automatic": false, "allowLargeDownload": true})
	req, _ = http.NewRequest(http.MethodPost, baseURL+"/api/setup/stream", bytes.NewReader(setupReqBody))
	req.Header.Set(auth.APITokenHeader, apiToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatalf("POST /api/setup/stream: %v", err)
	}
	setupOut, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(setupOut), `"status":"ok"`) {
		t.Fatalf("Setup failed: status=%d body=%s", resp.StatusCode, setupOut)
	}

	// 3. After Setup succeeds, the managed job server MUST have started/recovered so GET /v1/jobs returns 200!
	req, _ = http.NewRequest(http.MethodGet, baseURL+"/v1/jobs", nil)
	req.Header.Set(auth.APITokenHeader, apiToken)
	resp, err = client.Do(req)
	if err != nil {
		t.Fatalf("GET /v1/jobs after setup recovery: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on /v1/jobs after setup recovered managed job server, got %d", resp.StatusCode)
	}
}

func TestManagedJobServerCleanedUpIfServerNewFails(t *testing.T) {
	bundleDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	pidFile := filepath.Join(bundleDir, "child.pid")
	jobScript := filepath.Join(scriptsDir, "run-wgsextract.sh")
	body := fmt.Sprintf(`#!/bin/sh
echo $$ > %q
printf '{"url":"http://127.0.0.1:41234/v1","token":"cleanup-test-token"}\n'
sleep 30
`, pidFile)
	if err := os.WriteFile(jobScript, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	manifestJSON := `{
		"id": "wgs-extract",
		"jobServer": {
			"command": {
				"executable": "{{bundleRoot}}/scripts/run-wgsextract.sh",
				"arguments": ["serve", "--ready-json"]
			},
			"startupTimeoutSeconds": 5
		},
		"pages": []
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	// Pass a nonexistent --next-dir so server.New fails AFTER the managed job server starts.
	err := runServe([]string{
		"--host", "127.0.0.1",
		"--port", "0",
		"--bundle", bundleDir,
		"--next-dir", filepath.Join(t.TempDir(), "does-not-exist"),
		"--manage-job-server",
	})
	if err == nil {
		t.Fatal("expected runServe to fail on nonexistent --next-dir")
	}

	// Verify the spawned managed job server child process was cleaned up and is NOT leaked!
	rawPID, perr := os.ReadFile(pidFile)
	if perr != nil {
		t.Fatalf("expected child script to have started and written pidFile: %v", perr)
	}
	pid, perr := strconv.Atoi(strings.TrimSpace(string(rawPID)))
	if perr != nil || pid <= 0 {
		t.Fatalf("invalid child pid %q", rawPID)
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if err := syscall.Kill(pid, 0); err != nil {
			return // process is dead -> cleaned up!
		}
		time.Sleep(25 * time.Millisecond)
	}
	_ = syscall.Kill(pid, syscall.SIGKILL)
	t.Fatalf("managed job server child PID %d leaked after server.New failed!", pid)
}
