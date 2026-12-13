package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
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

// P1 #13: Verify runServe production wiring (NO injected ToolsInventoryProvider or StorageClassifier)
// runs real deps/list tool inventory (never falling back to /v1/system) and classifies storage paths.
func TestRunServeProductionToolsAndStorageWithoutInjectedProviders(t *testing.T) {
	var hitSystem atomic.Bool
	var hitDepsList atomic.Bool
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer upstream-secret-tok" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		switch {
		case r.URL.Path == "/v1/system":
			hitSystem.Store(true)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"cpu": 8, "memory_gb": 32})
		case r.Method == http.MethodPost && r.URL.Path == "/v1/ops/deps/list":
			hitDepsList.Store(true)
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusAccepted)
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "job-deps-1"})
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-deps-1/events":
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("event: done\ndata: {\"status\":\"succeeded\"}\n\n"))
		case r.Method == http.MethodGet && r.URL.Path == "/v1/jobs/job-deps-1":
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":     "job-deps-1",
				"status": "succeeded",
				"result": map[string]any{
					"details": map[string]any{
						"tools": []map[string]any{
							{
								"name":    "WGSExtract-cli",
								"group":   "mandatory",
								"path":    "/usr/local/bin/wgsextract",
								"version": "wgsextract 0.12.3",
							},
							{
								"name":    "samtools",
								"group":   "mandatory",
								"path":    "/usr/local/bin/samtools",
								"version": "samtools 1.21",
							},
						},
					},
				},
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer upstream.Close()

	wsDir := t.TempDir()
	portFile := filepath.Join(t.TempDir(), "prod.port")
	token := strings.Repeat("P", 32)
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", token)
	t.Setenv("GFC_UPSTREAM_TOKEN", "upstream-secret-tok")

	errCh := make(chan error, 1)
	go func() {
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--upstream", upstream.URL,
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

	// 1. POST /api/next/tools must invoke deps/list, NOT /v1/system, and return normalized tools + provenance!
	resp, body := postJSON("/api/next/tools", `{"diagnostics":true}`)
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/next/tools failed: %d %s", resp.StatusCode, string(body))
	}
	if hitSystem.Load() {
		t.Fatal("POST /api/next/tools must NOT query /v1/system")
	}
	if !hitDepsList.Load() {
		t.Fatal("POST /api/next/tools did not invoke /v1/ops/deps/list")
	}
	var toolsDoc struct {
		Status     string           `json:"status"`
		CLIVersion string           `json:"cliVersion"`
		Tools      []map[string]any `json:"tools"`
	}
	if err := json.Unmarshal(body, &toolsDoc); err != nil {
		t.Fatalf("decode tools response: %v body=%s", err, string(body))
	}
	if toolsDoc.Status != "ok" || toolsDoc.CLIVersion != "0.12.3" || len(toolsDoc.Tools) != 2 {
		t.Fatalf("unexpected tools inventory response: %s", string(body))
	}

	// 2. POST /api/next/settings/storage must classify cloud & local paths with HTTP 200 (no 503!).
	cloudCandidate := filepath.Join(wsDir, "OneDrive - Personal", "genomes")
	cloudPayload, _ := json.Marshal(map[string]any{"candidate": cloudCandidate})
	resp, body = postJSON("/api/next/settings/storage", string(cloudPayload))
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
	badOriginResp, _ := client.Do(badOriginReq)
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
	reopen, err := jobs.NewManager(jobs.ManagerOptions{JobsDir: jobsDir, Allowed: []string{allowedDir}})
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
