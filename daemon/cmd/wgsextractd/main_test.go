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

func TestRunServeLauncherTokenNotEmbeddedInHTML(t *testing.T) {
	nextDir := t.TempDir()
	classicDir := t.TempDir()
	htmlTemplate := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body>ok</body></html>`
	if err := os.WriteFile(filepath.Join(nextDir, "index.html"), []byte(htmlTemplate), 0o644); err != nil {
		t.Fatalf("write next index: %v", err)
	}
	if err := os.WriteFile(filepath.Join(classicDir, "index.html"), []byte(htmlTemplate), 0o644); err != nil {
		t.Fatalf("write classic index: %v", err)
	}

	// 1. Launcher-injected GFC_API_TOKEN MUST NOT appear in unauthenticated loopback HTML!
	portFile := filepath.Join(t.TempDir(), "launcher.port")
	launcherToken := strings.Repeat("L", 36)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", launcherToken)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--next-dir", nextDir,
			"--classic-web-dir", classicDir,
		})
	}()

	var port int
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(portFile); err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				port = p
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("timed out waiting for launcher.port")
	}

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	for _, path := range []string{"/next/", "/classic/"} {
		resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d%s", port, path))
		if err != nil {
			t.Fatalf("GET %s: %v", path, err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status = %d", path, resp.StatusCode)
		}
		if !strings.Contains(string(body), `<meta name="gfc-api-token" content="">`) {
			t.Fatalf("GET %s expected empty token placeholder when GFC_API_TOKEN injected by launcher, got: %s", path, body)
		}
		if strings.Contains(string(body), launcherToken) {
			t.Fatalf("SECURITY REGRESSION: GET %s leaked launcher GFC_API_TOKEN in HTML: %s", path, body)
		}
	}

	// Shut down cleanly using launcherToken.
	req, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/api/shutdown", port), strings.NewReader("{}"))
	req.Header.Set(auth.APITokenHeader, launcherToken)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/shutdown status = %d", resp.StatusCode)
	}
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe exit")
	}

	// 2. Standalone mode (no GFC_API_TOKEN): daemon generates a browser bootstrap token and embeds it.
	portFile2 := filepath.Join(t.TempDir(), "standalone.port")
	t.Setenv("GFC_PORT_FILE", portFile2)
	t.Setenv("GFC_API_TOKEN", "")

	errCh2 := make(chan error, 1)
	go func() {
		errCh2 <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--next-dir", nextDir,
		})
	}()

	var port2 int
	deadline = time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(portFile2); err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				port2 = p
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	if port2 == 0 {
		t.Fatal("timed out waiting for standalone.port")
	}

	resp, err = client.Get(fmt.Sprintf("http://127.0.0.1:%d/next/", port2))
	if err != nil {
		t.Fatalf("standalone GET /next/: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	const prefix = `<meta name="gfc-api-token" content="`
	idx := strings.Index(string(body), prefix)
	if idx < 0 {
		t.Fatalf("standalone HTML missing token meta tag: %s", body)
	}
	rest := string(body)[idx+len(prefix):]
	end := strings.IndexByte(rest, '"')
	if end < 32 {
		t.Fatalf("standalone HTML did not embed generated bootstrap token: %s", body)
	}
	embeddedToken := rest[:end]

	req2, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/api/shutdown", port2), strings.NewReader("{}"))
	req2.Header.Set(auth.APITokenHeader, embeddedToken)
	req2.Header.Set("Content-Type", "application/json")
	resp2, err := client.Do(req2)
	if err != nil {
		t.Fatalf("standalone shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, resp2.Body)
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("standalone shutdown status = %d", resp2.StatusCode)
	}
	select {
	case err := <-errCh2:
		if err != nil {
			t.Fatalf("standalone runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for standalone runServe exit")
	}
}

func TestRunServeRejectsNonLoopbackUpstreamAndPasswordHashFlag(t *testing.T) {
	t.Setenv("GFC_UPSTREAM_TOKEN", "backend-secret-token")
	for _, bad := range []string{"http://localhost:8000", "http://192.0.2.10:8000", "http://127.0.0.1:8000/sub"} {
		if err := runServe([]string{"--upstream", bad}); err == nil {
			t.Fatalf("expected runServe to reject --upstream %q", bad)
		}
	}
	// Missing GFC_UPSTREAM_TOKEN with valid numeric loopback upstream must also fail.
	t.Setenv("GFC_UPSTREAM_TOKEN", "")
	if err := runServe([]string{"--upstream", "http://127.0.0.1:8000"}); err == nil {
		t.Fatal("expected runServe to reject --upstream without GFC_UPSTREAM_TOKEN")
	}
	// Removed CLI flag --remote-password-hash must be rejected by flag parsing (P2-3).
	if err := runServe([]string{"--remote-password-hash", "scrypt$ln=15,r=8,p=1$abc$def"}); err == nil {
		t.Fatal("expected --remote-password-hash CLI flag to be rejected")
	}
}
