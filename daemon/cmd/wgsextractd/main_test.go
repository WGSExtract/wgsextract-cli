package main

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
)

func TestRunServePortFileHandshakeAndShutdown(t *testing.T) {
	portFile := filepath.Join(t.TempDir(), "backend.port")
	token := strings.Repeat("t", 32)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{"--host", "127.0.0.1", "--port", "0"})
	}()

	var port int
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		raw, err := os.ReadFile(portFile)
		if err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				port = p
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("timed out waiting for GFC_PORT_FILE")
	}

	// Verify GFC_API_TOKEN was removed from process environment so child processes cannot inherit it.
	if got := os.Getenv("GFC_API_TOKEN"); got != "" {
		t.Fatalf("expected GFC_API_TOKEN to be scrubbed from env, got %q", got)
	}

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/healthz", port))
	if err != nil {
		t.Fatalf("GET /healthz: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on /healthz, got %d", resp.StatusCode)
	}

	req, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/api/shutdown", port), strings.NewReader("{}"))
	req.Header.Set(auth.APITokenHeader, token)
	req.Header.Set("Content-Type", "application/json")
	resp, err = client.Do(req)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 on /api/shutdown, got %d", resp.StatusCode)
	}

	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe returned error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe to exit after /api/shutdown")
	}
}
