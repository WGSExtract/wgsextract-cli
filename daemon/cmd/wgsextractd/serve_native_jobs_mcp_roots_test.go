package main

import (
	"encoding/json"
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
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func findRepoPythonForCLI(t *testing.T) string {
	t.Helper()
	candidates := []string{
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "python.exe"),
		"python3",
	}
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
		if strings.Contains(cand, string(filepath.Separator)) {
			var err error
			abs, err = filepath.Abs(cand)
			if err != nil {
				continue
			}
			if _, err := os.Stat(abs); err != nil {
				continue
			}
		}
		cmd := exec.Command(abs, "-c", "import wgsextract_cli.server.worker")
		if err := cmd.Run(); err == nil {
			return abs
		}
	}
	return ""
}

func waitForPortFile(t *testing.T, portFile string, errCh <-chan error) int {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		select {
		case err := <-errCh:
			t.Fatalf("runServe exited early before writing port file: %v", err)
		default:
		}
		if raw, err := os.ReadFile(portFile); err == nil {
			if p, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && p > 0 {
				return p
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for port file %s", portFile)
	return 0
}

// P0-1: Real end-to-end execution test proving a real worker.py query submitted via
// wgsextractd --native-jobs (and via /mcp) reaches status="succeeded" both with an active
// workspace-activity directory (parent-admitted workspace_lease) and with no desktop data dir
// (workspace_lease=null).
func TestRunServeNativeJobsRealWorkerEndToEnd(t *testing.T) {
	pyExec := findRepoPythonForCLI(t)
	if pyExec == "" {
		t.Skip("repo Python/Pixi environment with wgsextract_cli unavailable; skipping real worker.py e2e test")
	}

	cases := []struct {
		name             string
		createDesktopDir bool
	}{
		{name: "with_parent_workspace_lease", createDesktopDir: true},
		{name: "without_desktop_dir_null_lease", createDesktopDir: false},
	}

	for _, tc := range cases {
		if runtime.GOOS != "linux" && tc.createDesktopDir {
			continue
		}
		t.Run(tc.name, func(t *testing.T) {
			// runServe intentionally exercises default discovery; it has no activity-dir option.
			tmp := testhome.Isolate(t)
			if runtime.GOOS == "linux" && tc.createDesktopDir {
				if err := os.MkdirAll(jobs.StandardDesktopDataDir(), 0o700); err != nil {
					t.Fatal(err)
				}
			}

			jobsDir := filepath.Join(tmp, "jobs")
			allowedDir := filepath.Join(tmp, "allowed")
			if err := os.MkdirAll(allowedDir, 0o755); err != nil {
				t.Fatal(err)
			}
			cfgFile := filepath.Join(tmp, "config.toml")
			if err := os.WriteFile(cfgFile, []byte("result_card = true\n"), 0o600); err != nil {
				t.Fatal(err)
			}
			portFile := filepath.Join(tmp, "e2e.port")
			mcpDiscFile := filepath.Join(tmp, "mcp.json")
			token := strings.Repeat("W", 36)
			t.Setenv("GFC_PORT_FILE", portFile)
			t.Setenv("GFC_API_TOKEN", token)

			errCh := make(chan error, 1)
			go func() {
				errCh <- runServe([]string{
					"--host", "127.0.0.1",
					"--port", "0",
					"--native-jobs",
					"--jobs-dir", jobsDir,
					"--config-file", cfgFile,
					"--mcp",
					"--mcp-discovery-file", mcpDiscFile,
					"--allow", allowedDir,
					"--python", pyExec,
				})
			}()

			port := waitForPortFile(t, portFile, errCh)
			baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
			client := &http.Client{
				Timeout:   45 * time.Second,
				Transport: &http.Transport{DisableKeepAlives: true},
			}

			discRaw, err := os.ReadFile(mcpDiscFile)
			if err != nil {
				t.Fatalf("read mcp discovery file: %v", err)
			}
			var disc struct {
				Token string `json:"token"`
			}
			if err := json.Unmarshal(discRaw, &disc); err != nil || disc.Token == "" {
				t.Fatalf("invalid mcp discovery file %q: %v", string(discRaw), err)
			}

			// 1. Real worker.py query via native HTTP POST /v1/ops/tools/list?wait=30 -> MUST reach succeeded!
			httpReq, _ := http.NewRequest(http.MethodPost, baseURL+"/v1/ops/tools/list?wait=30", strings.NewReader(`{}`))
			httpReq.Header.Set("Content-Type", "application/json")
			httpReq.Header.Set(auth.APITokenHeader, token)
			httpResp, err := client.Do(httpReq)
			if err != nil {
				t.Fatalf("POST /v1/ops/tools/list: %v", err)
			}
			httpBody, _ := io.ReadAll(httpResp.Body)
			httpResp.Body.Close()
			if httpResp.StatusCode != http.StatusOK {
				t.Fatalf("POST /v1/ops/tools/list status=%d body=%s", httpResp.StatusCode, string(httpBody))
			}
			var httpJob struct {
				ID     string         `json:"id"`
				Status string         `json:"status"`
				Result map[string]any `json:"result"`
			}
			if err := json.Unmarshal(httpBody, &httpJob); err != nil {
				t.Fatalf("unmarshal HTTP job: %v (%s)", err, string(httpBody))
			}
			if httpJob.Status != "succeeded" || httpJob.Result == nil || httpJob.Result["status"] != "ok" {
				t.Fatalf("expected real worker.py HTTP job to reach succeeded/ok, got status=%q body=%s", httpJob.Status, string(httpBody))
			}

			// 2. Real worker.py query via /mcp tools/call (tools_list) with progressToken -> MUST stream progress and reach succeeded!
			doMCP := func(sid, accept, payload string) (*http.Response, string) {
				req, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(payload))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer "+disc.Token)
				if accept != "" {
					req.Header.Set("Accept", accept)
				}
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

			initResp, _ := doMCP("", "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
			sid := initResp.Header.Get(mcp.HeaderSessionID)

			// Verify MCP ephemeral store does NOT expose the desktop HTTP job!
			_, listBody := doMCP(sid, "", `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
			if strings.Contains(listBody, httpJob.ID) {
				t.Fatalf("SECURITY REGRESSION: MCP list_jobs exposed desktop HTTP job %s: %s", httpJob.ID, listBody)
			}

			// Run real tools_list query over MCP with progressToken.
			qResp, qBody := doMCP(sid, "application/json, text/event-stream",
				`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"tools_list","arguments":{},"_meta":{"progressToken":"e2e-tok"}}}`)
			if qResp.StatusCode != http.StatusOK {
				t.Fatalf("MCP tools_list status=%d body=%s", qResp.StatusCode, qBody)
			}
			if !strings.HasPrefix(qResp.Header.Get("Content-Type"), "text/event-stream") {
				t.Fatalf("expected text/event-stream for MCP progressToken query, got %q (body=%s)", qResp.Header.Get("Content-Type"), qBody)
			}
			if !strings.Contains(qBody, `"method":"notifications/progress"`) || !strings.Contains(qBody, `"progressToken":"e2e-tok"`) {
				t.Fatalf("expected notifications/progress in MCP SSE stream:\n%s", qBody)
			}
			if !strings.Contains(qBody, `"status":"succeeded"`) || !strings.Contains(qBody, `"isError":false`) {
				t.Fatalf("expected real worker.py MCP query to reach succeeded with isError=false:\n%s", qBody)
			}

			// Clean shutdown.
			activity := jobs.DefaultServerActivityDir()
			if rel, err := filepath.Rel(tmp, activity); err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
				t.Fatalf("default activity outside isolated home: %q", activity)
			}
			if info, err := os.Stat(activity); err != nil || !info.IsDir() {
				t.Fatalf("default activity was not created: %v", err)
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
			if shutResp.StatusCode != http.StatusOK {
				t.Fatalf("shutdown status=%d", shutResp.StatusCode)
			}
			select {
			case err := <-errCh:
				if err != nil {
					t.Fatalf("runServe error: %v", err)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("timed out waiting for runServe exit")
			}
		})
	}
}

// P0-2 + P2-1a: Standalone mode with --mcp (and NO --native-jobs/--jobs-dir/--workspace-dir/--app-support-dir)
// provisions an ephemeral MCP manager, gives MCP its own per-launch credential never embedded in HTML,
// rejects MCP token on desktop routes, and rejects browser bootstrap token on /mcp.
func TestRunServeStandaloneMCPOnlyProvisionsEphemeralManagerAndIsolatesToken(t *testing.T) {
	tmp := t.TempDir()
	nextDir := filepath.Join(tmp, "next")
	if err := os.MkdirAll(nextDir, 0o755); err != nil {
		t.Fatal(err)
	}
	html := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body>ok</body></html>`
	if err := os.WriteFile(filepath.Join(nextDir, "index.html"), []byte(html), 0o644); err != nil {
		t.Fatal(err)
	}
	portFile := filepath.Join(tmp, "standalone-mcp.port")
	mcpDiscFile := filepath.Join(tmp, "mcp.json")
	t.Setenv("GFC_PORT_FILE", portFile)
	t.Setenv("GFC_API_TOKEN", "") // standalone mode: daemon generates browser bootstrap token

	errCh := make(chan error, 1)
	go func() {
		// Deliberately NO --native-jobs, NO --jobs-dir, NO --workspace-dir, NO --app-support-dir!
		errCh <- runServe([]string{
			"--host", "127.0.0.1",
			"--port", "0",
			"--next-dir", nextDir,
			"--mcp",
			"--mcp-discovery-file", mcpDiscFile,
		})
	}()

	port := waitForPortFile(t, portFile, errCh)
	baseURL := fmt.Sprintf("http://127.0.0.1:%d", port)
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	// Extract browser bootstrap token from /next/ HTML.
	resp, err := client.Get(baseURL + "/next/")
	if err != nil {
		t.Fatalf("GET /next/: %v", err)
	}
	htmlBody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	const prefix = `<meta name="gfc-api-token" content="`
	idx := strings.Index(string(htmlBody), prefix)
	if idx < 0 {
		t.Fatalf("missing token meta tag in HTML: %s", htmlBody)
	}
	rest := string(htmlBody)[idx+len(prefix):]
	end := strings.IndexByte(rest, '"')
	if end < 32 {
		t.Fatalf("invalid embedded desktop token in HTML: %s", htmlBody)
	}
	browserToken := rest[:end]

	// Read dedicated MCP credential from discovery file.
	discRaw, err := os.ReadFile(mcpDiscFile)
	if err != nil {
		t.Fatalf("read mcp discovery file: %v", err)
	}
	var disc struct {
		Token string `json:"token"`
	}
	if err := json.Unmarshal(discRaw, &disc); err != nil || disc.Token == "" {
		t.Fatalf("invalid mcp discovery: %s", discRaw)
	}
	mcpToken := disc.Token

	if mcpToken == browserToken {
		t.Fatal("SECURITY REGRESSION: MCP token equals standalone browser bootstrap token")
	}
	if strings.Contains(string(htmlBody), mcpToken) {
		t.Fatal("SECURITY REGRESSION: MCP credential was embedded in standalone HTML")
	}

	// Browser bootstrap token MUST be rejected by /mcp.
	badMCP, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	badMCP.Header.Set("Content-Type", "application/json")
	badMCP.Header.Set("Authorization", "Bearer "+browserToken)
	badMCPResp, err := client.Do(badMCP)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, badMCPResp.Body)
	badMCPResp.Body.Close()
	if badMCPResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: browser bootstrap token accepted by /mcp (%d)", badMCPResp.StatusCode)
	}

	// MCP token MUST be rejected by desktop /api/shutdown.
	badDesk, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader(`{}`))
	badDesk.Header.Set("Content-Type", "application/json")
	badDesk.Header.Set(auth.APITokenHeader, mcpToken)
	badDeskResp, err := client.Do(badDesk)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, badDeskResp.Body)
	badDeskResp.Body.Close()
	if badDeskResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: MCP token accepted by desktop /api/shutdown (%d)", badDeskResp.StatusCode)
	}

	// Ephemeral MCP manager MUST be provisioned and serve list_jobs cleanly even without --jobs-dir/--workspace-dir/--app-support-dir!
	initReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`))
	initReq.Header.Set("Content-Type", "application/json")
	initReq.Header.Set("Authorization", "Bearer "+mcpToken)
	initResp, err := client.Do(initReq)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, initResp.Body)
	initResp.Body.Close()
	sid := initResp.Header.Get(mcp.HeaderSessionID)
	if initResp.StatusCode != http.StatusOK || sid == "" {
		t.Fatalf("MCP initialize failed: status=%d sid=%q", initResp.StatusCode, sid)
	}

	listReq, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`))
	listReq.Header.Set("Content-Type", "application/json")
	listReq.Header.Set("Authorization", "Bearer "+mcpToken)
	listReq.Header.Set(mcp.HeaderSessionID, sid)
	listResp, err := client.Do(listReq)
	if err != nil {
		t.Fatal(err)
	}
	listBody, _ := io.ReadAll(listResp.Body)
	listResp.Body.Close()
	if listResp.StatusCode != http.StatusOK || !strings.Contains(string(listBody), `"isError":false`) || !strings.Contains(string(listBody), `"jobs":[]`) {
		t.Fatalf("expected ephemeral MCP manager to answer list_jobs cleanly, got %d: %s", listResp.StatusCode, string(listBody))
	}

	// Shut down cleanly with browser bootstrap token and verify discovery file is removed.
	shutReq, _ := http.NewRequest(http.MethodPost, baseURL+"/api/shutdown", strings.NewReader(`{}`))
	shutReq.Header.Set("Content-Type", "application/json")
	shutReq.Header.Set(auth.APITokenHeader, browserToken)
	shutResp, err := client.Do(shutReq)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, shutResp.Body)
	shutResp.Body.Close()
	if shutResp.StatusCode != http.StatusOK {
		t.Fatalf("shutdown status=%d", shutResp.StatusCode)
	}
	select {
	case err := <-errCh:
		if err != nil {
			t.Fatalf("runServe error: %v", err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for runServe exit")
	}
	if _, statErr := os.Stat(mcpDiscFile); !os.IsNotExist(statErr) {
		t.Fatalf("expected --mcp-discovery-file removed on shutdown, stat err=%v", statErr)
	}
}

// P1-7: Verify startup rejects network/device roots from BOTH --allow and TOML config.toml
// lexically before initializing any manager or preflight bridge.
func TestRunServeRejectsNetworkAndDeviceRootsFromFlagAndTOML(t *testing.T) {
	tmp := t.TempDir()
	jobsDir := filepath.Join(tmp, "jobs")

	for _, bad := range []string{`\\server\share`, `//server/share`, `\\?\C:\Temp`, `\??\C:\Temp`} {
		err := runServe([]string{"--host", "127.0.0.1", "--port", "0", "--native-jobs", "--jobs-dir", jobsDir, "--allow", bad})
		if err == nil {
			t.Fatalf("expected runServe to reject --allow %q", bad)
		}
	}

	cfgFile := filepath.Join(tmp, "config.toml")
	if err := os.WriteFile(cfgFile, []byte("server_allowed_paths = [\"\\\\\\\\server\\\\share\"]\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := runServe([]string{"--host", "127.0.0.1", "--port", "0", "--mcp", "--config-file", cfgFile}); err == nil {
		t.Fatal("expected runServe to reject UNC root from config.toml server_allowed_paths")
	}
}
