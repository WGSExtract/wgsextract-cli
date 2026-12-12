//go:build !windows

package main

import (
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestManagedJobServerPublishesPortImmediatelyAndCleansUpOnShutdown(t *testing.T) {
	bundleDir := t.TempDir()
	scriptsDir := filepath.Join(bundleDir, "scripts", "posix")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	pidFile := filepath.Join(bundleDir, "child.pid")
	jobScript := filepath.Join(scriptsDir, "run-wgsextract.sh")
	// Delay 4s before printing ready JSON so a synchronous startup would block port publishing.
	body := fmt.Sprintf(`#!/bin/sh
echo $$ > %q
sleep 4
printf '{"url":"http://127.0.0.1:41235/v1","token":"async-ready-token"}\n'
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
			"startupTimeoutSeconds": 10
		},
		"pages": []
	}`
	if err := os.WriteFile(filepath.Join(bundleDir, "manifest.json"), []byte(manifestJSON), 0o600); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(t.TempDir(), "backend.port")
	token := "test-desktop-token-0123456789abcdef0123456789abcdef"
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	started := time.Now()
	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--bundle", bundleDir,
			"--manage-job-server",
		})
	}()

	// Port file MUST appear well before the 4s managed-job-server delay.
	var boundPort int
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(portFile); err == nil {
			if parsed, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && parsed > 0 {
				boundPort = parsed
				break
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	if boundPort == 0 {
		t.Fatalf("expected GFC_PORT_FILE to be published within 2s despite slow managed job server (elapsed %v)", time.Since(started))
	}

	// Verify desktop /healthz responds immediately.
	resp, err := http.Get(fmt.Sprintf("http://127.0.0.1:%d/healthz", boundPort))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /healthz = %d, want 200", resp.StatusCode)
	}

	// Wait briefly until the async child script starts so we verify shutdown cleans it up.
	waitChild := time.Now().Add(2 * time.Second)
	var childPID int
	for time.Now().Before(waitChild) {
		if raw, err := os.ReadFile(pidFile); err == nil {
			if parsed, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && parsed > 0 {
				childPID = parsed
				break
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	if childPID == 0 {
		t.Fatal("expected async managed job server child to start")
	}

	// Request desktop shutdown via /api/shutdown.
	req, _ := http.NewRequest(
		http.MethodPost,
		fmt.Sprintf("http://127.0.0.1:%d/api/shutdown", boundPort),
		strings.NewReader("{}"),
	)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-GFC-Token", token)
	sresp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	sresp.Body.Close()
	if sresp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/shutdown = %d, want 200", sresp.StatusCode)
	}

	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe returned error: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for runServe shutdown")
	}

	// Verify the async managed job server child was terminated on shutdown.
	deadDeadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadDeadline) {
		if err := syscall.Kill(childPID, 0); err != nil {
			return
		}
		time.Sleep(25 * time.Millisecond)
	}
	_ = syscall.Kill(childPID, syscall.SIGKILL)
	t.Fatalf("async managed job server child PID %d leaked after shutdown", childPID)
}
