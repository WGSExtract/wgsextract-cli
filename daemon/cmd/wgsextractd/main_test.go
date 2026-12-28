package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/server"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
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

func TestRunServeRejectsRemovedLegacyFlags(t *testing.T) {
	// Removed legacy flags --upstream, --manage-job-server, and --remote-password-hash must be rejected.
	for _, args := range [][]string{
		{"--upstream", "http://127.0.0.1:8000"},
		{"--manage-job-server"},
		{"--remote-password-hash", "scrypt$ln=15,r=8,p=1$abc$def"},
	} {
		if err := runServe(args); err == nil {
			t.Fatalf("expected legacy flag %v to be rejected", args)
		}
	}
}

// Verify runServe production wiring classifies storage paths without injected providers.
func TestRunServeProductionStorageWithoutInjectedProviders(t *testing.T) {
	wsDir := t.TempDir()
	portFile := filepath.Join(t.TempDir(), "prod.port")
	token := strings.Repeat("P", 32)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--workspace-dir", wsDir,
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
		t.Fatal("timed out waiting for prod.port")
	}

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	postJSON := func(path, body string) (*http.Response, []byte) {
		req, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d%s", port, path), strings.NewReader(body))
		req.Header.Set(auth.APITokenHeader, token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST %s: %v", path, err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, b
	}

	// POST /api/next/settings/storage must classify cloud & local paths with HTTP 200 (no 503!).
	cloudCandidate := filepath.Join(wsDir, "OneDrive - Personal", "genomes")
	cloudPayload, _ := json.Marshal(map[string]any{"candidate": cloudCandidate})
	resp, body := postJSON("/api/next/settings/storage", string(cloudPayload))
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/storage (cloud) failed: %d %s", resp.StatusCode, string(body))
	}
	var storageDoc struct {
		Placement map[string]any `json:"placement"`
	}
	_ = json.Unmarshal(body, &storageDoc)
	if storageDoc.Placement["candidate"] != "cloud" {
		t.Fatalf("expected candidate='cloud', got %s", string(body))
	}

	localPayload, _ := json.Marshal(map[string]any{"candidate": wsDir})
	resp, body = postJSON("/api/next/settings/storage", string(localPayload))
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/settings/storage (local) failed: %d %s", resp.StatusCode, string(body))
	}
	storageDoc.Placement = nil
	_ = json.Unmarshal(body, &storageDoc)
	if storageDoc.Placement["candidate"] != nil {
		t.Fatalf("expected local temp dir placement=nil, got %s", string(body))
	}

	// Clean shutdown.
	resp, _ = postJSON("/api/shutdown", `{}`)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("shutdown status = %d", resp.StatusCode)
	}
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe exit")
	}
}

func TestRunServeNativeJobsAndMCPEndToEndSmoke(t *testing.T) {
	// 1. --native-jobs without --jobs-dir/--workspace-dir/--app-support-dir must fail cleanly.
	if err := runServe([]string{"--host", "127.0.0.1", "--port", "0", "--native-jobs"}); err == nil {
		t.Fatal("expected error when --native-jobs has no jobs directory")
	}

	// 2. Full end-to-end smoke test for --native-jobs --jobs-dir --mcp --allow.
	tmp := t.TempDir()
	jobsDir := filepath.Join(tmp, "jobs")
	allowedDir := filepath.Join(tmp, "allowed")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatalf("mkdir allowed: %v", err)
	}
	portFile := filepath.Join(tmp, "native.port")
	mcpDiscFile := filepath.Join(tmp, "mcp.json")
	token := strings.Repeat("N", 36)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--native-jobs",
			"--jobs-dir", jobsDir,
			"--mcp",
			"--mcp-discovery-file", mcpDiscFile,
			"--allow", allowedDir,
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
		t.Fatal("timed out waiting for native.port")
	}

	// Read dedicated per-launch MCP credential from discovery file and verify isolation from desktop token.
	discRaw, err := os.ReadFile(mcpDiscFile)
	if err != nil {
		t.Fatalf("read mcp discovery file: %v", err)
	}
	var discDoc struct {
		URL   string `json:"url"`
		Token string `json:"token"`
	}
	if err := json.Unmarshal(discRaw, &discDoc); err != nil {
		t.Fatalf("unmarshal mcp discovery file: %v", err)
	}
	mcpToken := discDoc.Token
	if mcpToken == "" || mcpToken == token {
		t.Fatalf("expected dedicated per-launch MCP token distinct from desktop token, got %q", mcpToken)
	}

	// GFC_API_TOKEN must remain scrubbed from process environment.
	if got := os.Getenv("GFC_API_TOKEN"); got != "" {
		t.Fatalf("expected GFC_API_TOKEN scrubbed, got %q", got)
	}

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// Native GET /v1/jobs returns 200 with desktop token, and rejects MCP token with 401!
	jobsReq, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/jobs", nil)
	jobsReq.Header.Set(auth.APITokenHeader, token)
	jobsResp, err := client.Do(jobsReq)
	if err != nil {
		t.Fatalf("GET /v1/jobs: %v", err)
	}
	jobsBody, _ := io.ReadAll(jobsResp.Body)
	jobsResp.Body.Close()
	if jobsResp.StatusCode != http.StatusOK || !strings.Contains(string(jobsBody), `"jobs":[]`) {
		t.Fatalf("GET /v1/jobs = %d: %s", jobsResp.StatusCode, jobsBody)
	}

	mcpOnDesktopReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader(`{}`))
	mcpOnDesktopReq.Header.Set(auth.APITokenHeader, mcpToken)
	mcpOnDesktopReq.Header.Set("Content-Type", "application/json")
	mcpOnDesktopResp, err := client.Do(mcpOnDesktopReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown with MCP token: %v", err)
	}
	_, _ = io.Copy(io.Discard, mcpOnDesktopResp.Body)
	mcpOnDesktopResp.Body.Close()
	if mcpOnDesktopResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: MCP token must be rejected by /api/shutdown, got %d", mcpOnDesktopResp.StatusCode)
	}

	// /mcp rejects unauthenticated, desktop-token, and cross-origin requests.
	unauthReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	unauthReq.Header.Set("Content-Type", "application/json")
	unauthResp, err := client.Do(unauthReq)
	if err != nil {
		t.Fatalf("unauth /mcp: %v", err)
	}
	_, _ = io.Copy(io.Discard, unauthResp.Body)
	unauthResp.Body.Close()
	if unauthResp.StatusCode != http.StatusUnauthorized || unauthResp.Header.Get("WWW-Authenticate") != "Bearer" {
		t.Fatalf("expected 401 + WWW-Authenticate on /mcp, got %d (%q)", unauthResp.StatusCode, unauthResp.Header.Get("WWW-Authenticate"))
	}

	desktopOnMCPReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	desktopOnMCPReq.Header.Set("Content-Type", "application/json")
	desktopOnMCPReq.Header.Set("Authorization", "Bearer "+token)
	desktopOnMCPResp, err := client.Do(desktopOnMCPReq)
	if err != nil {
		t.Fatalf("desktop token on /mcp: %v", err)
	}
	_, _ = io.Copy(io.Discard, desktopOnMCPResp.Body)
	desktopOnMCPResp.Body.Close()
	if desktopOnMCPResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: desktop token must be rejected on /mcp, got %d", desktopOnMCPResp.StatusCode)
	}

	badOriginReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	badOriginReq.Header.Set("Content-Type", "application/json")
	badOriginReq.Header.Set("Authorization", "Bearer "+mcpToken)
	badOriginReq.Header.Set("Origin", "https://attacker.invalid")
	badOriginResp, err := client.Do(badOriginReq)
	if err != nil {
		t.Fatalf("bad-origin request: %v", err)
	}
	_, _ = io.Copy(io.Discard, badOriginResp.Body)
	badOriginResp.Body.Close()
	if badOriginResp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for cross-origin /mcp, got %d", badOriginResp.StatusCode)
	}

	// Authorized MCP flow: initialize -> notifications/initialized -> ping -> tools/call(list_jobs).
	doMCP := func(sid, payload string) (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(payload))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+mcpToken)
		if sid != "" {
			req.Header.Set(mcp.HeaderSessionID, sid)
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST /mcp: %v", err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, string(b)
	}

	initResp, initBody := doMCP("", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
	if initResp.StatusCode != http.StatusOK || !strings.Contains(initBody, `"protocolVersion":"2025-11-25"`) {
		t.Fatalf("MCP initialize failed: %d %s", initResp.StatusCode, initBody)
	}
	sid := initResp.Header.Get(mcp.HeaderSessionID)
	if sid == "" {
		t.Fatal("missing Mcp-Session-Id from /mcp initialize")
	}

	nResp, _ := doMCP(sid, `{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	if nResp.StatusCode != http.StatusAccepted {
		t.Fatalf("notifications/initialized status = %d", nResp.StatusCode)
	}

	pingResp, pingBody := doMCP(sid, `{"jsonrpc":"2.0","id":2,"method":"ping"}`)
	if pingResp.StatusCode != http.StatusOK || !strings.Contains(pingBody, `"result":{}`) {
		t.Fatalf("MCP ping failed: %d %s", pingResp.StatusCode, pingBody)
	}

	listJobsResp, listJobsBody := doMCP(sid, `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
	if listJobsResp.StatusCode != http.StatusOK || !strings.Contains(listJobsBody, `"isError":false`) || !strings.Contains(listJobsBody, `"jobs":[]`) {
		t.Fatalf("MCP list_jobs failed: %d %s", listJobsResp.StatusCode, listJobsBody)
	}

	// Clean shutdown releases owner.guard on jobsDir.
	shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader(`{}`))
	shutReq.Header.Set(auth.APITokenHeader, token)
	shutReq.Header.Set("Content-Type", "application/json")
	shutResp, err := client.Do(shutReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, shutResp.Body)
	shutResp.Body.Close()
	if shutResp.StatusCode != http.StatusOK {
		t.Fatalf("shutdown status = %d", shutResp.StatusCode)
	}

	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for native runServe exit")
	}

	// Verify owner.guard was released cleanly by opening a fresh Manager on jobsDir.
	reopen, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}}))
	if err != nil {
		t.Fatalf("expected owner.guard released after shutdown, got: %v", err)
	}
	_ = reopen.Close(context.Background())
}

func TestRunServeNativeLibraryFlag(t *testing.T) {
	base := t.TempDir()
	if real, err := filepath.EvalSymlinks(base); err == nil {
		base = real
	}
	wsDir := filepath.Join(base, "workspace")
	appSupportDir := filepath.Join(base, "app-support")
	// Keep the OS cache separate so this catches desktop writes outside app-owned storage.
	t.Setenv("HOME", base)
	t.Setenv("USERPROFILE", base)
	t.Setenv("LOCALAPPDATA", filepath.Join(base, "local-app-data"))
	t.Setenv("XDG_CACHE_HOME", filepath.Join(base, "cache"))
	t.Setenv("XDG_DATA_HOME", filepath.Join(base, "data"))
	osCacheDir, err := os.UserCacheDir()
	if err != nil {
		t.Fatal(err)
	}
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(wsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(base, "lib.port")
	token := strings.Repeat("L", 40)
	t.Setenv("GFC_API_TOKEN", token)
	t.Setenv("GFC_PORT_FILE", portFile)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--workspace-dir", wsDir,
			"--app-support-dir", appSupportDir,
			"--native-library",
			"--mygenomes-dir", allowedDir,
			"--allow", allowedDir,
		})
	}()

	var port int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if raw, err := os.ReadFile(portFile); err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				port = p
				break
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("timed out waiting for --native-library port file")
	}

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Timeout: 5 * time.Second}

	// Verify /v1/library, /v1/disks, /v1/browse, and POST /v1/library/people all work natively.
	doReq := func(method, path, body string) (*http.Response, string) {
		t.Helper()
		var rdr io.Reader
		if body != "" {
			rdr = strings.NewReader(body)
		}
		req, err := http.NewRequest(method, baseURL+path, rdr)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(auth.APITokenHeader, token)
		if body != "" {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", method, path, err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, string(b)
	}

	resp, libBody := doReq(http.MethodGet, "/v1/library", "")
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/library: %d %s", resp.StatusCode, libBody)
	}
	var libDoc struct {
		Version string `json:"version"`
	}
	if err := json.Unmarshal([]byte(libBody), &libDoc); err != nil || len(libDoc.Version) != 64 {
		t.Fatalf("unexpected /v1/library body: %s", libBody)
	}

	resp, disksBody := doReq(http.MethodGet, "/v1/disks", "")
	if resp.StatusCode != http.StatusOK || !strings.Contains(disksBody, `"disks":[{`) {
		t.Fatalf("GET /v1/disks: %d %s", resp.StatusCode, disksBody)
	}

	resp, browseBody := doReq(http.MethodGet, "/v1/browse", "")
	if resp.StatusCode != http.StatusOK || !strings.Contains(browseBody, `"kind":"directory"`) {
		t.Fatalf("GET /v1/browse: %d %s", resp.StatusCode, browseBody)
	}

	resp, createBody := doReq(http.MethodPost, "/v1/library/people", fmt.Sprintf(`{"version":%q,"name":"CLI Person"}`, libDoc.Version))
	if resp.StatusCode != http.StatusOK || !strings.Contains(createBody, `"person_id":"`) {
		t.Fatalf("POST /v1/library/people: %d %s", resp.StatusCode, createBody)
	}

	resp, _ = doReq(http.MethodPost, "/api/shutdown", "{}")
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("shutdown status = %d", resp.StatusCode)
	}
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for --native-library runServe exit")
	}
	cacheFiles, err := filepath.Glob(filepath.Join(appSupportDir, "library-cache", "*", "library-scan-cache.v1.json"))
	if err != nil || len(cacheFiles) != 1 {
		t.Fatalf("desktop scan cache must be inside app-owned storage: files=%v err=%v", cacheFiles, err)
	}
	if _, err := os.Stat(filepath.Join(osCacheDir, "wgsextract", "library-cache")); !os.IsNotExist(err) {
		t.Fatalf("desktop must not leave a shared CLI library-cache hierarchy: %v", err)
	}
}

func TestRunServeNativeLibraryRequiresRegistryPath(t *testing.T) {
	allowedDir := t.TempDir()
	t.Setenv("GFC_API_TOKEN", strings.Repeat("M", 40))

	err := runServe([]string{
		"--host", "127.0.0.1",
		"--port", "0",
		"--native-library",
		"--allow", allowedDir,
	})
	if err == nil || !strings.Contains(err.Error(), "--native-library requires") {
		t.Fatalf("expected startup validation error when --native-library has no registry path, got: %v", err)
	}
}

func TestReadServerBoolFromConfigRefusesFlatKeyFallback(t *testing.T) {
	dir := t.TempDir()
	flatCfg := filepath.Join(dir, "flat.toml")
	if err := os.WriteFile(flatCfg, []byte("server_allow_reference_removal = true\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if readServerBoolFromConfig(flatCfg, "allow_reference_removal") {
		t.Fatalf("top-level server_allow_reference_removal must NOT enable reference removal")
	}

	tableCfg := filepath.Join(dir, "table.toml")
	if err := os.WriteFile(tableCfg, []byte("[server]\nallow_reference_removal = true\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if !readServerBoolFromConfig(tableCfg, "allow_reference_removal") {
		t.Fatalf("[server].allow_reference_removal = true must enable reference removal")
	}
}

func findMigrationPythonForMainTest(t *testing.T) string {
	t.Helper()
	if envPy := strings.TrimSpace(os.Getenv("WGSE_PYTHON")); envPy != "" {
		return envPy
	}
	if py := findRepoPythonForCLI(t); py != "" {
		return py
	}
	t.Skip("wgsextract_cli Python environment not available on PATH or .pixi")
	return ""
}

func TestRunServeNativeJobsMigratesLegacyRecordsOnStartup(t *testing.T) {
	pyExec := findMigrationPythonForMainTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	cfgFile := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgFile, []byte("# test workspace\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	bamPath := filepath.Join(ws, "sample.bam")
	legacyJobID := "20260301-120000-cov001"
	legacyJob := map[string]any{
		"schema":   jobs.RecordSchema,
		"id":       legacyJobID,
		"op":       legacyOp("info:coverage-sample"),
		"kind":     "job",
		"params":   map[string]any{"input": bamPath, "outdir": ws},
		"status":   "succeeded",
		"created":  "2026-03-01T12:00:00+00:00",
		"finished": "2026-03-01T12:01:00+00:00",
		"result": map[string]any{
			"schema":    "wgsextract.result/1",
			"command":   legacyCmd("info:coverage-sample"),
			"status":    "ok",
			"exit_code": 0,
			"inputs": []map[string]any{
				{
					"role":        "input",
					"kind":        "bam",
					"path":        bamPath,
					"exists":      true,
					"size_bytes":  4096,
					"mtime":       "2026-03-01T11:00:00+00:00",
					"fingerprint": "wgse-fp1:" + strings.Repeat("b", 64),
				},
			},
			"outputs":   []any{},
			"metrics":   map[string]any{"ard_mapped": 29.5, "reads_mapped_pct": 98.7},
			"warnings":  []any{},
			"resources": []any{},
		},
	}
	rawJob, err := json.MarshalIndent(legacyJob, "", "  ")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(jobsDir, legacyJobID+".json"), append(rawJob, '\n'), 0o600); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(t.TempDir(), "migrate.port")
	token := strings.Repeat("R", 36)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--native-jobs",
			"--workspace-dir", ws,
			"--config-file", cfgFile,
			"--python", pyExec,
		})
	}()

	port := waitForPortFile(t, portFile, errCh)
	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	req, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/jobs/"+legacyJobID+"?full=1", nil)
	req.Header.Set(auth.APITokenHeader, token)
	req.Header.Set("X-WGSE-Job-Inputs", "1")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("GET /v1/jobs/%s: %v", legacyJobID, err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/jobs/%s status = %d: %s", legacyJobID, resp.StatusCode, string(body))
	}

	var got struct {
		Op     string         `json:"op"`
		Params map[string]any `json:"params"`
		Result map[string]any `json:"result"`
	}
	if err := json.Unmarshal(body, &got); err != nil {
		t.Fatalf("decode job response: %v (%s)", err, string(body))
	}
	if got.Op != jobs.CoverageOp {
		t.Fatalf("expected migrated op %q, got %q (body=%s)", jobs.CoverageOp, got.Op, string(body))
	}
	if cmd, _ := got.Result["command"].(string); cmd != "qc coverage" {
		t.Fatalf("expected migrated result.command='qc coverage', got %#v", got.Result["command"])
	}

	// Verify on-disk record was rewritten with params.quick=true and extracts a valid coverage receipt.
	diskRec, err := jobs.ReadRecord(filepath.Join(jobsDir, legacyJobID+".json"))
	if err != nil {
		t.Fatalf("ReadRecord %s: %v", legacyJobID, err)
	}
	if diskRec.Op != jobs.CoverageOp {
		t.Fatalf("on-disk op = %q, want %q", diskRec.Op, jobs.CoverageOp)
	}
	if quick, _ := diskRec.Params["quick"].(bool); !quick {
		t.Fatalf("expected on-disk params.quick=true, got %#v", diskRec.Params)
	}
	if receipt := jobs.ExtractCoverageReceipt(diskRec, 0, false); receipt == nil || !receipt.Summary.Sampled || receipt.Summary.MeanDepth == nil || *receipt.Summary.MeanDepth != 29.5 {
		t.Fatalf("expected valid sampled coverage receipt from migrated on-disk record, got %+v", receipt)
	}

	// Marker must live in the single authoritative <state> directory (<workspace>/command-migration.json).
	if _, err := os.Stat(filepath.Join(ws, jobs.MigrationMarkerFilename)); err != nil {
		t.Fatalf("expected migration marker in authoritative state dir %s: %v", ws, err)
	}
	if _, err := os.Stat(filepath.Join(ws, "server", jobs.MigrationMarkerFilename)); err == nil {
		t.Fatal("marker must not be split into <workspace>/server/command-migration.json")
	}

	shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader("{}"))
	shutReq.Header.Set(auth.APITokenHeader, token)
	shutReq.Header.Set("Content-Type", "application/json")
	shutResp, err := client.Do(shutReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, shutResp.Body)
	shutResp.Body.Close()
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe exit")
	}
}

func TestRunServeRefusesNewerDataBeforeWriting(t *testing.T) {
	newer := fmt.Sprintf(`{"schema":%q,"version":%d,"migrated_roots":[]}`,
		jobs.MigrationMarkerSchema, jobs.ExpectedMigrationVersion+1)
	library := []string{"--native-library", "--library-registry", "state/server/library.json", "--mygenomes-dir", "genomes"}
	for _, tc := range []struct {
		name, markerDir, marker string
		args                    []string
		want                    error
	}{
		{"library before jobs", "state", newer, append([]string{"--native-jobs", "--jobs-dir", "state/server/jobs"}, library...), jobs.ErrNewerData},
		{"library only", "state", newer, library, jobs.ErrNewerData},
		{"library, damaged marker", "state", "{", library, jobs.ErrUnreadableMarker},
		{"cli-only", "state", newer, append([]string{"--cli-only"}, library...), jobs.ErrNewerData},
		{"read-only MCP", "ws", newer, []string{"--native-jobs", "--mcp"}, jobs.ErrNewerData},
		{"desktop workspace preparation", "ws", newer, []string{"--native-jobs", "--bundle", "bundle"}, jobs.ErrNewerData},
		{"app folder", "app", newer, []string{"--native-jobs"}, jobs.ErrNewerData},
		{"configured state folder", "cli-state", newer, library, jobs.ErrNewerData},
		{"configured state folder, desktop workspace", "cli-state", newer, []string{"--native-jobs", "--bundle", "bundle"}, jobs.ErrNewerData},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := t.TempDir()
			for name, content := range map[string]string{
				"ws/config.toml": fmt.Sprintf("state_directory = %q\n", filepath.ToSlash(filepath.Join(root, "cli-state"))),
				// Opening this library writes a genome folder for Joe.
				"state/server/library.json":                       `{"revision":"1","people":{"joe":{"name":"Joe","created":true}}}`,
				"bundle/manifest.json":                            `{"id":"fixture","displayName":"Fixture","pages":[]}`,
				tc.markerDir + "/" + jobs.MigrationMarkerFilename: tc.marker,
			} {
				path := filepath.Join(root, filepath.FromSlash(name))
				if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			files := func() string {
				var out []string
				_ = filepath.WalkDir(root, func(path string, entry os.DirEntry, err error) error {
					out = append(out, path)
					if err == nil && !entry.IsDir() {
						raw, _ := os.ReadFile(path)
						out = append(out, string(raw))
					}
					return err
				})
				return strings.Join(out, "\n")
			}
			before := files()
			t.Setenv("GFC_PORT_FILE", filepath.Join(t.TempDir(), "newer.port"))
			t.Setenv("GFC_API_TOKEN", strings.Repeat("S", 36))

			args := []string{
				"--host", "127.0.0.1", "--port", "0",
				"--workspace-dir", filepath.Join(root, "ws"), "--app-support-dir", filepath.Join(root, "app"),
				"--config-file", filepath.Join(root, "ws", "config.toml"),
				"--python", filepath.Join(root, "unused-python"),
			}
			for _, arg := range tc.args {
				if !strings.HasPrefix(arg, "--") {
					arg = filepath.Join(root, filepath.FromSlash(arg))
				}
				args = append(args, arg)
			}
			done := make(chan error, 1)
			go func() { done <- runServe(args) }()
			select {
			case err := <-done:
				if !errors.Is(err, tc.want) {
					t.Fatalf("runServe = %v, want %v", err, tc.want)
				}
				wantCode := exitNewerData
				if errors.Is(tc.want, jobs.ErrUnreadableMarker) {
					wantCode = exitUnreadableMarker
				}
				if code := serveExitCode(err); code != wantCode {
					t.Fatalf("exit code = %d, want %d", code, wantCode)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("the server started")
			}
			if after := files(); after != before {
				t.Fatalf("server wrote beside newer data:\n%s", after)
			}
		})
	}
}

func TestRunTestBundleRefusesNewerDataBeforeWriting(t *testing.T) {
	root := t.TempDir()
	bundle, users, workspace := filepath.Join(root, "bundle"), filepath.Join(root, "users"), filepath.Join(root, "workspace")
	for _, dir := range []string{bundle, users} {
		if err := os.Mkdir(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	marker := fmt.Sprintf(`{"schema":%q,"version":%d}`, jobs.MigrationMarkerSchema, jobs.ExpectedMigrationVersion+1)
	for path, content := range map[string]string{
		filepath.Join(bundle, "manifest.json"):             `{"id":"fixture","displayName":"Fixture","pages":[]}`,
		filepath.Join(users, jobs.MigrationMarkerFilename): marker,
	} {
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	log := filepath.Join(root, "test.log")
	code := runTestBundle([]string{
		"--workspace", workspace, "--users-workspace", users,
		"--log", log, "--report", filepath.Join(root, "report.json"), "--run-setup", "--quiet", bundle,
	})
	raw, _ := os.ReadFile(log)
	if code != 1 || !strings.Contains(string(raw), "written by a newer WGS Extract") {
		t.Fatalf("test-bundle = %d: %s", code, raw)
	}
	if _, err := os.Stat(workspace); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("test-bundle prepared the workspace: %v", err)
	}
}

func TestRunServeReadOnlyMCPSkipsStartupMigration(t *testing.T) {
	pyExec := findMigrationPythonForMainTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	cfgFile := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgFile, []byte("# test workspace\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	legacyJobID := "20260301-120001-cov002"
	jobFile := filepath.Join(jobsDir, legacyJobID+".json")
	legacyRaw := fmt.Sprintf(`{"schema":%q,"id":%q,"op":%q,"kind":"job","params":{"input":%q},"status":"succeeded","created":"2026-03-01T12:00:00+00:00"}`+"\n",
		jobs.RecordSchema, legacyJobID, legacyOp("info:coverage-sample"), filepath.Join(ws, "sample.bam"))
	if err := os.WriteFile(jobFile, []byte(legacyRaw), 0o600); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(t.TempDir(), "ro-mcp.port")
	token := strings.Repeat("S", 36)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--native-jobs",
			"--mcp",
			"--workspace-dir", ws,
			"--config-file", cfgFile,
			"--python", pyExec,
		})
	}()

	port := waitForPortFile(t, portFile, errCh)
	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader("{}"))
	shutReq.Header.Set(auth.APITokenHeader, token)
	shutReq.Header.Set("Content-Type", "application/json")
	shutResp, err := client.Do(shutReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, shutResp.Body)
	shutResp.Body.Close()
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for read-only MCP runServe exit")
	}

	after, err := os.ReadFile(jobFile)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(after), "\""+legacyOp("info:coverage-sample")+"\"") {
		t.Fatalf("read-only MCP must not migrate job record: %s", string(after))
	}
	if _, err := os.Stat(filepath.Join(ws, jobs.MigrationMarkerFilename)); err == nil {
		t.Fatal("read-only MCP must not write command-migration.json")
	}
	if _, err := os.Stat(filepath.Join(ws, "server", jobs.MigrationMarkerFilename)); err == nil {
		t.Fatal("read-only MCP must not write command-migration.json")
	}
}

func TestRunServeRefLibraryExcludedDoesNotRelaunchPython(t *testing.T) {
	pyExec := findMigrationPythonForMainTest(t)

	ws := t.TempDir()
	jobsDir := filepath.Join(ws, "server", "jobs")
	refDir := filepath.Join(ws, "references")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(refDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(refDir, "hg38.fa"), []byte(">chr1\nACGT\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	refJSON, _ := json.Marshal(refDir)
	cfgFile := filepath.Join(ws, "config.toml")
	if err := os.WriteFile(cfgFile, []byte("reference_library = "+string(refJSON)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	legacyJobID := "20260301-120002-cov003"
	legacyRaw := fmt.Sprintf(`{"schema":%q,"id":%q,"op":%q,"kind":"job","params":{"input":%q},"status":"succeeded","created":"2026-03-01T12:00:00+00:00"}`+"\n",
		jobs.RecordSchema, legacyJobID, legacyOp("info:coverage-sample"), filepath.Join(ws, "sample.bam"))
	if err := os.WriteFile(filepath.Join(jobsDir, legacyJobID+".json"), []byte(legacyRaw), 0o600); err != nil {
		t.Fatal(err)
	}

	// First run migrates jobsDir and writes <ws>/command-migration.json.
	runOnce := func(pythonBin string) {
		t.Helper()
		portFile := filepath.Join(t.TempDir(), "ref.port")
		token := strings.Repeat("F", 36)
		t.Setenv("GFC_PORT_FILE", portFile)
		t.Setenv("GFC_API_TOKEN", token)
		errCh := make(chan error, 1)
		go func() {
			errCh <- runServe([]string{
				"--host", "127.0.0.1",
				"--port", "0",
				"--native-jobs",
				"--prewarm-python=false",
				"--workspace-dir", ws,
				"--config-file", cfgFile,
				"--python", pythonBin,
			})
		}()
		port := waitForPortFile(t, portFile, errCh)
		baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
		client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
		shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader("{}"))
		shutReq.Header.Set(auth.APITokenHeader, token)
		shutReq.Header.Set("Content-Type", "application/json")
		resp, err := client.Do(shutReq)
		if err != nil {
			t.Fatalf("POST /api/shutdown: %v", err)
		}
		_, _ = io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
		select {
		case err := <-errCh:
			if err != nil {
				t.Fatalf("runServe error: %v", err)
			}
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for runServe exit")
		}
	}

	runOnce(pyExec)

	// Second startup with a sentinel --python MUST hit Go fast-path
	// without spawning Python (verifying reference_library is NOT in requiredRoots).
	markerSentinel := filepath.Join(t.TempDir(), "python-ran")
	var sentinelScript string
	if runtime.GOOS == "windows" {
		sentinelScript = filepath.Join(t.TempDir(), "must-not-run-python.cmd")
		if err := os.WriteFile(sentinelScript, []byte("@echo off\r\necho ran > \""+markerSentinel+"\"\r\nexit /b 1\r\n"), 0o700); err != nil {
			t.Fatal(err)
		}
	} else {
		sentinelScript = filepath.Join(t.TempDir(), "must-not-run-python.sh")
		if err := os.WriteFile(sentinelScript, []byte("#!/bin/sh\necho ran > \""+markerSentinel+"\"\nexit 1\n"), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	runOnce(sentinelScript)
	if _, err := os.Stat(markerSentinel); err == nil {
		t.Fatal("second startup must not spawn Python when reference_library is populated")
	}
}

func Test2764DevOnlyWorkspacePropagatesToNativeAndMCPManagers(t *testing.T) {
	home := testhome.Isolate(t)
	t.Setenv("WGSEXTRACT_GUI_APP_DATA", "")
	t.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", "")

	var appBase string
	switch runtime.GOOS {
	case "darwin":
		appBase = filepath.Join(home, "Library", "Application Support")
	case "windows":
		appBase = filepath.Join(home, "AppData", "Local")
		t.Setenv("LOCALAPPDATA", appBase)
	default:
		appBase = filepath.Join(home, ".local", "share")
		t.Setenv("XDG_DATA_HOME", appBase)
	}

	devAppDir := filepath.Join(appBase, "WGSExtract-gui-dev")
	devWS := filepath.Join(home, "moved-dev-workspace")
	if err := os.MkdirAll(devAppDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(devWS, 0o700); err != nil {
		t.Fatal(err)
	}
	rawSettings, err := json.Marshal(map[string]any{
		"usersWorkspaces": map[string]any{"wgs-extract": devWS},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(devAppDir, "settings.json"), rawSettings, 0o600); err != nil {
		t.Fatal(err)
	}

	if got := resolveStartupWorkspaceDir(false, "", ""); got != devWS {
		t.Fatalf("resolveStartupWorkspaceDir(discovery) = %q, want %q", got, devWS)
	}
	if got := resolveStartupWorkspaceDir(true, "", ""); got != "" {
		t.Fatalf("resolveStartupWorkspaceDir(explicit) = %q, want empty", got)
	}

	if runtime.GOOS == "windows" {
		return
	}

	tmp := t.TempDir()
	jobsDir := filepath.Join(tmp, "jobs")
	allowedDir := filepath.Join(tmp, "allowed")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}
	workerLog := filepath.Join(tmp, "worker-requests.jsonl")
	fakePy := filepath.Join(tmp, "fake-python.sh")
	script := fmt.Sprintf(`#!/bin/sh
if [ "$2" = "wgsextract_cli.server.plan_helper" ]; then
  if [ "$3" = "--serve" ]; then
    printf '%%s\n' '{"ready":true,"protocol":1}'
  fi
  while IFS= read -r body; do
    case "$body" in
      *'"list_ops"'*)
        printf '%%s\n' '{"ok":true,"data":[{"op":"ref/status","tool_name":"ref_status","command":"ref status","kind":"query","summary":"status","certification":"tested","input_schema":{"type":"object","properties":{}}}]}'
        ;;
      *'"list_lookups"'*)
        printf '%%s\n' '{"ok":true,"data":[]}'
        ;;
      *)
        printf '%%s\n' '{"ok":true,"data":{"op":"ref/status","kind":"query","params":{},"outdir":"","canonical_op":"ref/status"}}'
        ;;
    esac
  done
  exit 0
fi
if [ "$2" = "wgsextract_cli.server.worker" ]; then
  IFS= read -r line
  printf '%%s\n' "$line" >> %q
  printf '%%s\n' '{"event":"result","result":{"ok":true}}'
  exit 0
fi
exit 1
`, workerLog)
	if err := os.WriteFile(fakePy, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}

	portFile := filepath.Join(tmp, "dev-ws.port")
	mcpDiscFile := filepath.Join(tmp, "mcp.json")
	token := strings.Repeat("D", 36)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--native-jobs",
			"--jobs-dir", jobsDir,
			"--mcp",
			"--mcp-allow-jobs",
			"--mcp-discovery-file", mcpDiscFile,
			"--python", fakePy,
			"--allow", allowedDir,
		})
	}()

	var port int
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if raw, rerr := os.ReadFile(portFile); rerr == nil {
			if p, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && p > 0 {
				port = p
				break
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	if port == 0 {
		t.Fatal("timed out waiting for dev-ws.port")
	}

	discRaw, err := os.ReadFile(mcpDiscFile)
	if err != nil {
		t.Fatalf("read mcp discovery file: %v", err)
	}
	var discDoc struct {
		Token string `json:"token"`
	}
	if err := json.Unmarshal(discRaw, &discDoc); err != nil || discDoc.Token == "" {
		t.Fatalf("invalid mcp discovery doc: %s (%v)", discRaw, err)
	}

	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableKeepAlives: true}}

	// 1. Trigger a native job via /v1/ops/ref/status.
	nativeReq, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/ops/ref/status", strings.NewReader(`{}`))
	nativeReq.Header.Set(auth.APITokenHeader, token)
	nativeReq.Header.Set("Content-Type", "application/json")
	nativeResp, err := client.Do(nativeReq)
	if err != nil {
		t.Fatalf("POST /v1/ops/ref/status: %v", err)
	}
	nativeBody, _ := io.ReadAll(nativeResp.Body)
	nativeResp.Body.Close()
	if nativeResp.StatusCode != http.StatusAccepted && nativeResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/ops/ref/status = %d: %s", nativeResp.StatusCode, nativeBody)
	}

	// 2. Trigger an MCP job via /mcp initialize + tools/call.
	initReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}`))
	initReq.Header.Set("Authorization", "Bearer "+discDoc.Token)
	initReq.Header.Set("Content-Type", "application/json")
	initResp, err := client.Do(initReq)
	if err != nil {
		t.Fatalf("POST /mcp initialize: %v", err)
	}
	initBody, _ := io.ReadAll(initResp.Body)
	initResp.Body.Close()
	sessionID := initResp.Header.Get("Mcp-Session-Id")
	if initResp.StatusCode != http.StatusOK || sessionID == "" {
		t.Fatalf("POST /mcp initialize = %d session=%q: %s", initResp.StatusCode, sessionID, initBody)
	}

	mcpPayload := `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ref_status","arguments":{}}}`
	mcpReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(mcpPayload))
	mcpReq.Header.Set("Authorization", "Bearer "+discDoc.Token)
	mcpReq.Header.Set("Mcp-Session-Id", sessionID)
	mcpReq.Header.Set("Content-Type", "application/json")
	mcpResp, err := client.Do(mcpReq)
	if err != nil {
		t.Fatalf("POST /mcp tools/call: %v", err)
	}
	mcpBody, _ := io.ReadAll(mcpResp.Body)
	mcpResp.Body.Close()
	if mcpResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /mcp tools/call = %d: %s", mcpResp.StatusCode, mcpBody)
	}

	// Wait for both worker requests to be recorded.
	var loggedLines []string
	waitDeadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(waitDeadline) {
		if raw, rerr := os.ReadFile(workerLog); rerr == nil {
			trimmed := strings.TrimSpace(string(raw))
			if trimmed != "" {
				loggedLines = strings.Split(trimmed, "\n")
				if len(loggedLines) >= 2 {
					break
				}
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	if len(loggedLines) < 2 {
		t.Fatalf("expected 2 worker requests (native + MCP), got %d (%v)", len(loggedLines), loggedLines)
	}
	activity := jobs.DefaultServerActivityDir()
	if rel, err := filepath.Rel(home, activity); err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		t.Fatalf("default activity outside isolated home: %q", activity)
	}
	if info, err := os.Stat(activity); err != nil || !info.IsDir() {
		t.Fatalf("default activity was not created: %v", err)
	}
	for i, line := range loggedLines[:2] {
		var req map[string]any
		if err := json.Unmarshal([]byte(line), &req); err != nil {
			t.Fatalf("worker request %d malformed JSON: %v (%s)", i, err, line)
		}
		if got, _ := req["workspace_dir"].(string); got != devWS {
			t.Fatalf("worker request %d workspace_dir = %q, want dev workspace %q (full: %s)", i, got, devWS, line)
		}
		if cfgVal, exists := req["config"]; exists && cfgVal != nil {
			t.Fatalf("worker request %d config = %v, want omitted/nil in discovery mode", i, cfgVal)
		}
	}

	shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader(`{}`))
	shutReq.Header.Set(auth.APITokenHeader, token)
	shutReq.Header.Set("Content-Type", "application/json")
	shutResp, err := client.Do(shutReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown: %v", err)
	}
	_, _ = io.Copy(io.Discard, shutResp.Body)
	shutResp.Body.Close()
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe exit")
	}
}

func findRepoPythonForMainTest(t *testing.T) string {
	t.Helper()
	var candidates []string
	if envPy := strings.TrimSpace(os.Getenv("WGSE_PYTHON")); envPy != "" {
		candidates = append(candidates, envPy)
	}
	candidates = append(candidates,
		filepath.Join("..", "..", "..", ".pixi", "envs", "dev", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "dev", "python.exe"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "python.exe"),
		"python3",
		"python",
	)
	for _, cand := range candidates {
		abs := cand
		if cand == "python3" || cand == "python" {
			other := "python"
			if cand == "python" {
				other = "python3"
			}
			found, err := testruntime.Python(t, cand, other)
			if err != nil {
				continue
			}
			abs = found
		}
		if strings.ContainsAny(cand, `/\`) {
			var err error
			abs, err = filepath.Abs(cand)
			if err != nil {
				continue
			}
			if _, err := os.Stat(abs); err != nil {
				continue
			}
		}
		cmd := exec.Command(abs, "-c", "import wgsextract_cli.core.command_migration")
		if err := cmd.Run(); err == nil {
			return abs
		}
	}
	t.Skip("wgsextract_cli Python environment not available on PATH or .pixi")
	return ""
}

func setupLegacyConfigPathForMainTest(t *testing.T, home string) string {
	t.Helper()
	t.Setenv("HOME", home)
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, ".config", "wgsextract", "config.toml")
	case "windows":
		localAppData := filepath.Join(home, "AppData", "Local")
		t.Setenv("LOCALAPPDATA", localAppData)
		t.Setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", localAppData)
		return filepath.Join(localAppData, "theontho", "wgsextract", "config.toml")
	default:
		xdg := filepath.Join(home, ".config")
		t.Setenv("XDG_CONFIG_HOME", xdg)
		return filepath.Join(xdg, "wgsextract", "config.toml")
	}
}

func TestStartupMigrationMergedConfigVsExplicitConfigIsolation(t *testing.T) {
	pyExec := findRepoPythonForMainTest(t)

	writeLegacyManifest := func(t *testing.T, path string) []byte {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			t.Fatal(err)
		}
		raw, err := json.MarshalIndent(map[string]any{
			"schema":     "wgsextract.result/1",
			"command":    legacyCmd("info:calculate-coverage"),
			"status":     "ok",
			"exit_code":  0,
			"inputs":     []any{},
			"outputs":    []any{},
			"metrics":    map[string]any{},
			"warnings":   []any{},
			"resources":  []any{},
			"provenance": map[string]any{"version": "0.15.0"},
		}, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		raw = append(raw, '\n')
		if err := os.WriteFile(path, raw, 0o600); err != nil {
			t.Fatal(err)
		}
		return raw
	}

	readCommand := func(t *testing.T, path string) string {
		t.Helper()
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var doc map[string]any
		if err := json.Unmarshal(raw, &doc); err != nil {
			t.Fatal(err)
		}
		s, _ := doc["command"].(string)
		return s
	}

	// 1. Default merged config discovery (explicitConfig == false):
	//    Inherited reference_library & temp_directory inside workspace are excluded,
	//    and inherited mygenomes_library & output_directory outside workspace are migrated.
	t.Run("merged_discovery_honors_inherited_roots_and_exclusions", func(t *testing.T) {
		home := t.TempDir()
		ws := filepath.Join(home, "workspace")
		jobsDir := filepath.Join(ws, "server", "jobs")
		wsRefs := filepath.Join(ws, "inherited_refs")
		wsTmp := filepath.Join(ws, "inherited_tmp")
		wsData := filepath.Join(ws, "data")
		extMG := filepath.Join(home, "ext_mygenomes")
		extOut := filepath.Join(home, "ext_out")
		for _, d := range []string{jobsDir, wsRefs, wsTmp, wsData, extMG, extOut} {
			if err := os.MkdirAll(d, 0o700); err != nil {
				t.Fatal(err)
			}
		}

		legacyCfg := setupLegacyConfigPathForMainTest(t, home)
		if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
			t.Fatal(err)
		}
		legacyTOML := fmt.Sprintf(
			"reference_library = %q\ntemp_directory = %q\nmygenomes_library = %q\noutput_directory = %q\n",
			wsRefs, wsTmp, extMG, extOut,
		)
		if err := os.WriteFile(legacyCfg, []byte(legacyTOML), 0o600); err != nil {
			t.Fatal(err)
		}
		// Workspace config omits all four paths so they are inherited from legacy config.
		if err := os.WriteFile(filepath.Join(ws, "config.toml"), []byte("use_type = \"personal\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		refManifest := filepath.Join(wsRefs, "ref.manifest.json")
		tmpManifest := filepath.Join(wsTmp, "tmp.manifest.json")
		wsManifest := filepath.Join(wsData, "ws.manifest.json")
		mgManifest := filepath.Join(extMG, "mg.manifest.json")
		outManifest := filepath.Join(extOut, "out.manifest.json")
		origRef := writeLegacyManifest(t, refManifest)
		origTmp := writeLegacyManifest(t, tmpManifest)
		writeLegacyManifest(t, wsManifest)
		writeLegacyManifest(t, mgManifest)
		writeLegacyManifest(t, outManifest)

		effectiveDoc, effectiveCfgPath, err := server.LoadEffectiveStartupConfig(server.StartupConfigOptions{
			ExplicitConfigFile: "",
			WorkspaceDir:       ws,
		})
		if err != nil {
			t.Fatalf("LoadEffectiveStartupConfig: %v", err)
		}
		defaultOutdir := resolveConfiguredDefaultOutdirFromDoc(effectiveDoc)
		opts := buildStartupMigrationOptions(
			jobsDir, ws, "", false, effectiveCfgPath, effectiveDoc,
			nil, "", defaultOutdir, false, pyExec, nil,
		)
		if len(opts.ExcludeDirs) < 2 {
			t.Fatalf("expected inherited ExcludeDirs in merged discovery mode, got %v", opts.ExcludeDirs)
		}

		out, err := jobs.EnsureStartupMigration(context.Background(), opts)
		if err != nil {
			t.Fatalf("EnsureStartupMigration: %v", err)
		}
		if !out.RanPython {
			t.Fatalf("expected migration to run Python, got %+v", out)
		}

		if gotRef, _ := os.ReadFile(refManifest); string(gotRef) != string(origRef) {
			t.Fatalf("inherited reference_library inside workspace was modified:\n%s", gotRef)
		}
		if gotTmp, _ := os.ReadFile(tmpManifest); string(gotTmp) != string(origTmp) {
			t.Fatalf("inherited temp_directory inside workspace was modified:\n%s", gotTmp)
		}
		for _, p := range []string{wsManifest, mgManifest, outManifest} {
			if got := readCommand(t, p); got != "qc coverage" {
				t.Fatalf("%s command = %q, want 'qc coverage'", p, got)
			}
		}
	})

	// 2. Explicit --config-file (explicitConfig == true):
	//    Remains strictly isolated to that single file; legacy config paths are ignored.
	t.Run("explicit_config_file_remains_strictly_isolated", func(t *testing.T) {
		home := t.TempDir()
		ws := filepath.Join(home, "workspace")
		jobsDir := filepath.Join(ws, "server", "jobs")
		wsRefs := filepath.Join(ws, "legacy_refs_inside_ws")
		extMG := filepath.Join(home, "legacy_ext_mygenomes")
		extOut := filepath.Join(home, "legacy_ext_out")
		explicitOut := filepath.Join(home, "explicit_out")
		for _, d := range []string{jobsDir, wsRefs, extMG, extOut, explicitOut} {
			if err := os.MkdirAll(d, 0o700); err != nil {
				t.Fatal(err)
			}
		}

		legacyCfg := setupLegacyConfigPathForMainTest(t, home)
		if err := os.MkdirAll(filepath.Dir(legacyCfg), 0o700); err != nil {
			t.Fatal(err)
		}
		legacyTOML := fmt.Sprintf(
			"reference_library = %q\nmygenomes_library = %q\noutput_directory = %q\n",
			wsRefs, extMG, extOut,
		)
		if err := os.WriteFile(legacyCfg, []byte(legacyTOML), 0o600); err != nil {
			t.Fatal(err)
		}

		explicitCfg := filepath.Join(home, "isolated-config.toml")
		explicitTOML := fmt.Sprintf("output_directory = %q\n", explicitOut)
		if err := os.WriteFile(explicitCfg, []byte(explicitTOML), 0o600); err != nil {
			t.Fatal(err)
		}

		legacyMGManifest := filepath.Join(extMG, "mg.manifest.json")
		legacyOutManifest := filepath.Join(extOut, "out.manifest.json")
		wsRefManifest := filepath.Join(wsRefs, "in_ws.manifest.json")
		explicitOutManifest := filepath.Join(explicitOut, "explicit.manifest.json")
		origLegacyMG := writeLegacyManifest(t, legacyMGManifest)
		origLegacyOut := writeLegacyManifest(t, legacyOutManifest)
		writeLegacyManifest(t, wsRefManifest)
		writeLegacyManifest(t, explicitOutManifest)

		effectiveDoc, effectiveCfgPath, err := server.LoadEffectiveStartupConfig(server.StartupConfigOptions{
			ExplicitConfigFile: explicitCfg,
			WorkspaceDir:       ws,
		})
		if err != nil {
			t.Fatalf("LoadEffectiveStartupConfig: %v", err)
		}
		defaultOutdir := resolveConfiguredDefaultOutdirFromDoc(effectiveDoc)
		opts := buildStartupMigrationOptions(
			jobsDir, ws, "", true, effectiveCfgPath, effectiveDoc,
			nil, "", defaultOutdir, false, pyExec, nil,
		)
		if len(opts.ExcludeDirs) != 0 {
			t.Fatalf("expected empty ExcludeDirs in explicit --config-file mode, got %v", opts.ExcludeDirs)
		}

		out, err := jobs.EnsureStartupMigration(context.Background(), opts)
		if err != nil {
			t.Fatalf("EnsureStartupMigration: %v", err)
		}
		if !out.RanPython {
			t.Fatalf("expected migration to run Python, got %+v", out)
		}

		// Legacy external roots MUST remain untouched.
		if got, _ := os.ReadFile(legacyMGManifest); string(got) != string(origLegacyMG) {
			t.Fatalf("legacy mygenomes_library leaked into explicit --config-file run:\n%s", got)
		}
		if got, _ := os.ReadFile(legacyOutManifest); string(got) != string(origLegacyOut) {
			t.Fatalf("legacy output_directory leaked into explicit --config-file run:\n%s", got)
		}
		// Explicit config's output_directory and workspace file (not excluded by explicitCfg) ARE migrated.
		if got := readCommand(t, explicitOutManifest); got != "qc coverage" {
			t.Fatalf("explicit output_directory manifest command = %q, want 'qc coverage'", got)
		}
		if got := readCommand(t, wsRefManifest); got != "qc coverage" {
			t.Fatalf("workspace manifest (not excluded by explicitCfg) command = %q, want 'qc coverage'", got)
		}
	})
}

func legacyCmd(spec string) string { return strings.ReplaceAll(spec, ":", " ") }
func legacyOp(spec string) string  { return strings.ReplaceAll(spec, ":", "/") }

func TestJSONCommandsReportOutputFailure(t *testing.T) {
	input := filepath.Join(t.TempDir(), "sample.vcf")
	if err := os.WriteFile(input, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	closed, err := os.CreateTemp(t.TempDir(), "closed")
	if err != nil {
		t.Fatal(err)
	}
	closed.Close()
	original := os.Stdout
	os.Stdout = closed
	defer func() { os.Stdout = original }()
	if code := runSniff([]string{input}); code == 0 {
		t.Error("sniff succeeded despite failed JSON output")
	}
	if code := runProbeDataless(); code == 0 {
		t.Error("probe succeeded despite failed JSON output")
	}
}

func TestAtomicPublicationRemovesTempOnRenameFailure(t *testing.T) {
	for _, kind := range []string{"port", "mcp"} {
		t.Run(kind, func(t *testing.T) {
			parent := t.TempDir()
			dest := filepath.Join(parent, "existing-dir")
			if err := os.Mkdir(dest, 0o700); err != nil {
				t.Fatal(err)
			}
			var err error
			if kind == "port" {
				err = writePortFileAtomic(dest, 1234)
			} else {
				err = writeMCPDiscoveryAtomic(dest, "http://localhost", "private-token")
			}
			if err == nil {
				t.Fatal("expected rename failure")
			}
			entries, err := os.ReadDir(parent)
			if err != nil {
				t.Fatal(err)
			}
			if len(entries) != 1 {
				t.Fatalf("temporary file leaked: %v", entries)
			}
		})
	}
}
