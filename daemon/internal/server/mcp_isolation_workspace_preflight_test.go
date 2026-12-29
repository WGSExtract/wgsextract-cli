package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func findRepoPythonForServerTest(t *testing.T) string {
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
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		err := exec.CommandContext(ctx, abs, "-c", "import wgsextract_cli.server.worker").Run()
		cancel()
		if err == nil {
			return abs
		}
	}
	return ""
}

// P0-2 + P1-7: Verify server.New rejects identical MCPToken/APIToken, never embeds MCPToken in HTML,
// enforces mutual credential rejection, and lexically rejects network/device PreflightAllowed roots.
func TestMCPCredentialIsolationFromStandaloneHTMLAndRootValidation(t *testing.T) {
	t.Parallel()
	// Identical MCPToken and APIToken must be rejected by server.New.
	if _, err := New(Config{
		APIToken:   testDesktopToken,
		MCPEnabled: true,
		MCPToken:   testDesktopToken,
	}); err == nil {
		t.Fatal("expected server.New to reject MCPToken == APIToken")
	}

	// Network/device PreflightAllowed root must be rejected lexically by server.New.
	if _, err := New(Config{
		APIToken:         testDesktopToken,
		PreflightAllowed: []string{`\\server\share`},
	}); err == nil {
		t.Fatal("expected server.New to reject UNC PreflightAllowed root")
	}

	nextDir := t.TempDir()
	html := `<!doctype html><html><head><meta name="gfc-api-token" content=""></head><body>ok</body></html>`
	if err := os.WriteFile(filepath.Join(nextDir, "index.html"), []byte(html), 0o644); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:                   testDesktopToken,
		APITokenInjectedByLauncher: false, // standalone mode embeds desktop bootstrap token
		NextDistDir:                nextDir,
		MCPEnabled:                 true,
		MCPAllowJobs:               false,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	parsed, _ := url.Parse(ts.URL)
	srv.SetListenPort(mustParsePort(t, parsed.Port()))
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	mcpToken := srv.MCPToken()
	if mcpToken == "" || mcpToken == testDesktopToken {
		t.Fatalf("expected independent MCP token, got %q", mcpToken)
	}

	// Standalone HTML embeds desktop bootstrap token, NEVER the MCP credential.
	resp, err := client.Get(ts.URL + "/next/")
	if err != nil {
		t.Fatalf("GET /next/: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(body), testDesktopToken) {
		t.Fatalf("expected standalone HTML to embed desktop bootstrap token")
	}
	if strings.Contains(string(body), mcpToken) {
		t.Fatalf("SECURITY REGRESSION: standalone HTML leaked MCP credential")
	}

	// Browser bootstrap token MUST be rejected by /mcp.
	mcpReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	mcpReq.Header.Set("Content-Type", "application/json")
	mcpReq.Header.Set("Authorization", "Bearer "+testDesktopToken)
	mcpResp, err := client.Do(mcpReq)
	if err != nil {
		t.Fatalf("POST /mcp with desktop token: %v", err)
	}
	_, _ = io.Copy(io.Discard, mcpResp.Body)
	mcpResp.Body.Close()
	if mcpResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for browser bootstrap token on /mcp, got %d", mcpResp.StatusCode)
	}

	// MCP token MUST be rejected by desktop routes.
	deskReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/api/shutdown", strings.NewReader(`{}`))
	deskReq.Header.Set("Content-Type", "application/json")
	deskReq.Header.Set(auth.APITokenHeader, mcpToken)
	deskResp, err := client.Do(deskReq)
	if err != nil {
		t.Fatalf("POST /api/shutdown with MCP token: %v", err)
	}
	_, _ = io.Copy(io.Discard, deskResp.Body)
	deskResp.Body.Close()
	if deskResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for MCP token on desktop route, got %d", deskResp.StatusCode)
	}
}

// P1-1: MCP submissions MUST inherit the desktop's actual effective network-consent ceiling ("off"
// when consent is pending) with NO injected EffectiveNetworkMode callback.
func TestMCPInheritsDesktopNetworkConsentCeilingWithoutInjectedCallback(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	outDir := filepath.Join(allowedDir, "out")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatal(err)
	}
	settingsFile := filepath.Join(t.TempDir(), "app-settings.json")
	if err := os.WriteFile(settingsFile, []byte(`{"networkConsent":"pending","networkMode":"full"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	var (
		mu             sync.Mutex
		capturedNetCtx string
	)
	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{
			{
				Op:            "ref/get",
				ToolName:      "ref_get",
				Kind:          jobs.KindJob,
				Summary:       "Download reference genome",
				Certification: "tested",
			},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			mu.Lock()
			capturedNetCtx = req.Context.Network
			mu.Unlock()
			if req.Context.Network == "off" {
				return nil, &jobs.RequestError{
					Status:  http.StatusBadRequest,
					Code:    "network_off",
					Message: "Downloads are disabled while desktop network consent is pending.",
				}
			}
			return &jobs.PreparedSubmission{
				Op:           req.Op,
				Kind:         jobs.KindJob,
				Params:       req.Params,
				Outdir:       outDir,
				WriteFolders: []string{outDir},
			}, nil
		},
	}

	// NO EffectiveNetworkMode callback injected!
	srv, err := New(Config{
		APIToken:            testDesktopToken,
		AppSettingsFilePath: settingsFile,
		PreflightEvaluator:  pf,
		PreflightAllowed:    []string{allowedDir},
		MCPEnabled:          true,
		MCPAllowJobs:        true,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	parsed, _ := url.Parse(ts.URL)
	srv.SetListenPort(mustParsePort(t, parsed.Port()))
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	mcpToken := srv.MCPToken()

	doMCP := func(sid, payload string) (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(payload))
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

	initResp, _ := doMCP("", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
	sid := initResp.Header.Get(mcp.HeaderSessionID)

	// Client attempts to request network="full" on a download operation while desktop consent is pending.
	callResp, callBody := doMCP(sid, fmt.Sprintf(
		`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ref_get","arguments":{"genome":"hs38","network":"full","outdir":%q}}}`,
		outDir,
	))
	if callResp.StatusCode != http.StatusOK || !strings.Contains(callBody, `"isError":true`) || !strings.Contains(callBody, `"network_off"`) {
		t.Fatalf("expected download refused under pending desktop consent, got %d: %s", callResp.StatusCode, callBody)
	}
	mu.Lock()
	gotNet := capturedNetCtx
	mu.Unlock()
	if gotNet != "off" {
		t.Fatalf("SECURITY REGRESSION: expected PreflightContext.Network == %q under pending desktop consent, got %q", "off", gotNet)
	}

	// Also verify against real Python preflight bridge (when available) that a real download op gets capped to network="off".
	pyExec := findRepoPythonForServerTest(t)
	if pyExec == "" {
		return
	}
	pyPF := &jobs.PythonPreflightEvaluator{Executable: pyExec}
	realSrv, err := New(Config{
		APIToken:            testDesktopToken,
		AppSettingsFilePath: settingsFile,
		PreflightEvaluator:  pyPF,
		PreflightAllowed:    []string{allowedDir},
		MCPEnabled:          true,
		MCPAllowJobs:        true,
	})
	if err != nil {
		t.Fatalf("server.New(real py): %v", err)
	}
	defer realSrv.Close()
	pctx := realSrv.buildPreflightContext(realSrv.MCPJobManager(), true)
	if pctx.Network != "off" {
		t.Fatalf("expected buildPreflightContext Network=off, got %q", pctx.Network)
	}
	pctx.ConfigPath = filepath.Join(allowedDir, "config.toml")
	if err := os.WriteFile(pctx.ConfigPath, []byte("mygenomes_library = "+mustJSON(t, allowedDir)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	sub, pyErr := pyPF.PrepareSubmission(context.Background(), jobs.PrepareRequest{
		Op:      "library/examples/get",
		Params:  map[string]any{"example_ids": []string{"phase3-chrmt-vcf"}, "network": "full"},
		Context: pctx,
	})
	if pyErr != nil {
		if refusal, ok := pyErr.(*jobs.RequestError); ok && refusal.Code == "network_off" {
			return
		}
		t.Fatalf("real Python prepare: %v", pyErr)
	}
	if sub == nil {
		t.Fatal("real Python prepare returned nil submission")
	}
	{
		if sub.Params["network"] != "off" {
			t.Fatalf("SECURITY REGRESSION: real Python prepare_submission did not cap download network to off, got %v", sub.Params["network"])
		}
	}
}

// P1-3: MCP MUST use a separate ephemeral JobManager/history isolated from persistent desktop jobs,
// never expose or cancel desktop jobs, force Card=false in read-only mode, and remove its temp dir on Close.
func TestMCPEphemeralManagerIsolationFromDesktopHistoryAndCardOff(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}

	releaseDesktop := make(chan struct{})
	desktopStarted := make(chan struct{}, 1)
	var (
		mu            sync.Mutex
		mcpWorkerReqs []jobs.WorkerRequest
	)
	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, cancelCh <-chan struct{}) int {
				if req.Op == "call/small" {
					select {
					case desktopStarted <- struct{}{}:
					default:
					}
					select {
					case <-releaseDesktop:
						fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
						return 0
					case <-cancelCh:
						fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
						return 130
					}
				}
				mu.Lock()
				mcpWorkerReqs = append(mcpWorkerReqs, req)
				mu.Unlock()
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"metrics":{"ok":true}}}`)
				return 0
			})
		},
	}

	cardTrue := true
	desktopMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:       t.TempDir(),
		Allowed:        []string{allowedDir},
		Card:           &cardTrue,
		Spawner:        spawner,
		DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
	}))
	if err != nil {
		t.Fatalf("NewManager desktop: %v", err)
	}
	defer func() {
		close(releaseDesktop)
		_ = desktopMgr.Close(context.Background())
	}()

	// Pre-seed a finished desktop job AND a live running desktop job.
	seedRec := &jobs.JobRecord{
		Schema:  jobs.RecordSchema,
		ID:      "20261212-120000-desk01",
		Op:      "qc/coverage",
		Kind:    jobs.KindQuery,
		Params:  map[string]any{"input": inFile},
		Status:  jobs.StatusSucceeded,
		Created: "2026-12-12T12:00:00+00:00",
	}
	if err := desktopMgr.History().Save(seedRec); err != nil {
		t.Fatal(err)
	}
	liveDesktopSnap, err := desktopMgr.Submit(jobs.SubmitRequest{
		Op:     "call/small",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": inFile, "outdir": allowedDir},
	})
	if err != nil {
		t.Fatalf("desktop Submit: %v", err)
	}
	<-desktopStarted

	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{
			{Op: "qc/coverage", ToolName: "qc_coverage", Kind: jobs.KindQuery, Summary: "Coverage", Certification: "tested"},
			{Op: "call/small", ToolName: "call_small", Kind: jobs.KindJob, Summary: "Call small", Certification: "tested"},
		},
	}

	// Case A: MCP with MCPAllowJobs=true MUST NOT see or cancel desktop jobs!
	srvRW, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   desktopMgr,
		PreflightEvaluator: pf,
		MCPEnabled:         true,
		MCPAllowJobs:       true,
	})
	if err != nil {
		t.Fatalf("New srvRW: %v", err)
	}
	t.Cleanup(func() { _ = srvRW.Close() })
	mcpTempDir := srvRW.MCPJobManager().JobsDir()
	if mcpTempDir == desktopMgr.JobsDir() {
		t.Fatal("SECURITY REGRESSION: MCP must not share desktop manager JobsDir")
	}

	tsRW := httptest.NewServer(srvRW.Handler())
	t.Cleanup(tsRW.Close)
	parsedRW, _ := url.Parse(tsRW.URL)
	srvRW.SetListenPort(mustParsePort(t, parsedRW.Port()))
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	doMCPRW := func(sid, payload string) string {
		req, _ := http.NewRequest(http.MethodPost, tsRW.URL+"/mcp", strings.NewReader(payload))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+srvRW.MCPToken())
		if sid != "" {
			req.Header.Set(mcp.HeaderSessionID, sid)
		}
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("POST /mcp: %v", err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return string(b)
	}

	initReq, _ := http.NewRequest(http.MethodPost, tsRW.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`))
	initReq.Header.Set("Content-Type", "application/json")
	initReq.Header.Set("Authorization", "Bearer "+srvRW.MCPToken())
	initResp, err := client.Do(initReq)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, initResp.Body)
	initResp.Body.Close()
	sidRW := initResp.Header.Get(mcp.HeaderSessionID)

	listBody := doMCPRW(sidRW, `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
	if strings.Contains(listBody, seedRec.ID) || strings.Contains(listBody, liveDesktopSnap.ID()) {
		t.Fatalf("SECURITY REGRESSION: MCP list_jobs exposed desktop jobs: %s", listBody)
	}

	statusBody := doMCPRW(sidRW, fmt.Sprintf(`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"job_status","arguments":{"job_id":%q}}}`, seedRec.ID))
	if !strings.Contains(statusBody, `"unknown_job"`) {
		t.Fatalf("SECURITY REGRESSION: MCP job_status accessed desktop job: %s", statusBody)
	}

	cancelBody := doMCPRW(sidRW, fmt.Sprintf(`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"cancel_job","arguments":{"job_id":%q}}}`, liveDesktopSnap.ID()))
	if !strings.Contains(cancelBody, `"unknown_job"`) {
		t.Fatalf("SECURITY REGRESSION: MCP cancel_job cancelled desktop job: %s", cancelBody)
	}

	// Confirm the desktop job is still running untouched.
	if gotSnap, err := desktopMgr.Get(liveDesktopSnap.ID()); err != nil || gotSnap.Status() != jobs.StatusRunning {
		t.Fatalf("expected desktop job still running, got %+v err=%v", gotSnap, err)
	}

	tsRW.Close()
	_ = srvRW.Close()
	if _, statErr := os.Stat(mcpTempDir); !os.IsNotExist(statErr) {
		t.Fatalf("expected ephemeral MCP jobs dir %s removed on Server.Close, stat err=%v", mcpTempDir, statErr)
	}

	// Case B: Read-only MCP (MCPAllowJobs=false) MUST force Card=false even though desktopMgr has Card=true!
	srvRO, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   desktopMgr,
		PreflightEvaluator: pf,
		MCPEnabled:         true,
		MCPAllowJobs:       false,
	})
	if err != nil {
		t.Fatalf("New srvRO: %v", err)
	}
	defer srvRO.Close()

	tsRO := httptest.NewServer(srvRO.Handler())
	defer tsRO.Close()
	parsedRO, _ := url.Parse(tsRO.URL)
	srvRO.SetListenPort(mustParsePort(t, parsedRO.Port()))

	initReqRO, _ := http.NewRequest(http.MethodPost, tsRO.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`))
	initReqRO.Header.Set("Content-Type", "application/json")
	initReqRO.Header.Set("Authorization", "Bearer "+srvRO.MCPToken())
	initRespRO, err := client.Do(initReqRO)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, initRespRO.Body)
	initRespRO.Body.Close()
	sidRO := initRespRO.Header.Get(mcp.HeaderSessionID)

	qReq, _ := http.NewRequest(http.MethodPost, tsRO.URL+"/mcp", strings.NewReader(fmt.Sprintf(
		`{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"qc_coverage","arguments":{"input":%q}}}`, inFile,
	)))
	qReq.Header.Set("Content-Type", "application/json")
	qReq.Header.Set("Authorization", "Bearer "+srvRO.MCPToken())
	qReq.Header.Set(mcp.HeaderSessionID, sidRO)
	qResp, err := client.Do(qReq)
	if err != nil {
		t.Fatal(err)
	}
	qBody, _ := io.ReadAll(qResp.Body)
	qResp.Body.Close()
	if qResp.StatusCode != http.StatusOK || !strings.Contains(string(qBody), `"isError":false`) {
		t.Fatalf("read-only MCP query failed: %d %s", qResp.StatusCode, qBody)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(mcpWorkerReqs) != 1 || mcpWorkerReqs[0].Card == nil || *mcpWorkerReqs[0].Card != false {
		t.Fatalf("SECURITY REGRESSION: expected read-only MCP query WorkerRequest.Card=false, got %+v", mcpWorkerReqs)
	}
}

// P1-5: Workspace move MUST be refused while native job-manager or MCP mode is active.
func TestWorkspaceMoveRefusedWhileNativeJobsOrMCPActive(t *testing.T) {
	t.Parallel()
	wsDir := t.TempDir()
	destDir := filepath.Join(t.TempDir(), "new-workspace")
	if err := os.WriteFile(filepath.Join(wsDir, "config.toml"), []byte("# test\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:       t.TempDir(),
		Allowed:        []string{wsDir},
		DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	t.Run("mcp_active_refused", func(t *testing.T) {
		srv, err := New(Config{
			APIToken:       testDesktopToken,
			WorkspaceDir:   wsDir,
			ConfigFilePath: filepath.Join(wsDir, "config.toml"),
			MCPEnabled:     true,
		})
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		defer srv.Close()

		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()
		parsed, _ := url.Parse(ts.URL)
		srv.SetListenPort(mustParsePort(t, parsed.Port()))
		client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

		resp, body := doJSONString(t, client, http.MethodPost, ts.URL+"/api/workspace-location/move",
			map[string]any{"folder": destDir},
			map[string]string{auth.APITokenHeader: testDesktopToken},
		)
		if resp.StatusCode != http.StatusConflict || !strings.Contains(body, `"workspace_move_unsupported"`) {
			t.Fatalf("expected 409 workspace_move_unsupported, got %d: %s", resp.StatusCode, body)
		}
		if _, err := os.Stat(filepath.Join(wsDir, "config.toml")); err != nil {
			t.Fatalf("expected original workspace untouched: %v", err)
		}
	})

	t.Run("native_jobs_idle_relocates_and_rebinds", func(t *testing.T) {
		moveWS := filepath.Join(t.TempDir(), "ws-src")
		moveDest := filepath.Join(t.TempDir(), "ws-dest")
		jobsInWS := filepath.Join(moveWS, "server", "jobs")
		if err := os.MkdirAll(jobsInWS, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(moveWS, "config.toml"), []byte("output_directory = '"+filepath.Join(moveWS, "output")+"'\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		relocMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
			JobsDir:        jobsInWS,
			ConfigPath:     filepath.Join(moveWS, "config.toml"),
			Allowed:        []string{moveWS},
			DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
		}))
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		defer relocMgr.Close(context.Background())

		srv, err := New(Config{
			APIToken:         testDesktopToken,
			WorkspaceDir:     moveWS,
			ConfigFilePath:   filepath.Join(moveWS, "config.toml"),
			NativeJobManager: relocMgr,
		})
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		defer srv.Close()

		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()
		parsed, _ := url.Parse(ts.URL)
		srv.SetListenPort(mustParsePort(t, parsed.Port()))
		client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

		resp, body := doJSONString(t, client, http.MethodPost, ts.URL+"/api/workspace-location/move",
			map[string]any{"folder": moveDest},
			map[string]string{auth.APITokenHeader: testDesktopToken},
		)
		if resp.StatusCode != http.StatusOK || !strings.Contains(body, `"type":"complete"`) {
			t.Fatalf("expected 200 SSE complete for idle native workspace move, got %d: %s", resp.StatusCode, body)
		}
		if _, err := os.Stat(filepath.Join(moveDest, "config.toml")); err != nil {
			t.Fatalf("expected relocated config.toml at %s: %v", moveDest, err)
		}
		// Rebound native job manager must serve /v1/jobs cleanly from the new location.
		jResp, jBody := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/jobs", nil, map[string]string{auth.APITokenHeader: testDesktopToken})
		if jResp.StatusCode != http.StatusOK || !strings.Contains(jBody, `"jobs"`) {
			t.Fatalf("expected rebound /v1/jobs 200 after move, got %d: %s", jResp.StatusCode, jBody)
		}
		moved := acquireTestWorkspace(t, srv).mustSnapshot().nativeJobs
		if gotDir := moved.JobsDir(); gotDir != filepath.Join(moveDest, "server", "jobs") {
			t.Fatalf("expected rebound JobsDir=%s, got %s", filepath.Join(moveDest, "server", "jobs"), gotDir)
		}
		reopenOpts := moved.RelocateOptions("", "")
		if err := srv.Close(); err != nil {
			t.Fatal(err)
		}
		reopened, err := jobs.NewManager(reopenOpts)
		if err != nil {
			t.Fatalf("server shutdown retained moved jobs store: %v", err)
		}
		defer reopened.Close(context.Background())
	})
}

// P1-6: Shared preflight semaphore bounds BOTH HTTP /v1/estimate and MCP tools/list.
func TestSharedPreflightSemaphoreBoundsHTTPAndMCPTogether(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:       t.TempDir(),
		Allowed:        []string{allowedDir},
		DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	estEntered := make(chan struct{}, 1)
	estRelease := make(chan struct{})
	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{{Op: "tools/list", ToolName: "tools_list", Kind: jobs.KindQuery}},
		estimate: func(context.Context, jobs.EstimateRequest) (*jobs.Estimate, error) {
			select {
			case estEntered <- struct{}{}:
			default:
			}
			<-estRelease
			return readyEstimate(map[string]any{}), nil
		},
	}

	srv, err := New(Config{
		APIToken:               testDesktopToken,
		NativeJobManager:       mgr,
		PreflightEvaluator:     pf,
		MaxConcurrentPreflight: 1,
		MCPEnabled:             true,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	parsed, _ := url.Parse(ts.URL)
	srv.SetListenPort(mustParsePort(t, parsed.Port()))
	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}

	releaseEstimate := sync.OnceFunc(func() { close(estRelease) })
	defer releaseEstimate()
	// Initialize MCP session first while slot is free.
	initReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`))
	initReq.Header.Set("Content-Type", "application/json")
	initReq.Header.Set("Authorization", "Bearer "+srv.MCPToken())
	initResp, err := client.Do(initReq)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = io.Copy(io.Discard, initResp.Body)
	initResp.Body.Close()
	sid := initResp.Header.Get(mcp.HeaderSessionID)

	// Hold the single preflight slot inside POST /v1/estimate.
	estDone := make(chan int, 1)
	estErrors := make(chan error, 1)
	go func() {
		code, _, err := parityRequest(http.MethodPost, ts.URL+"/v1/estimate", map[string]any{"op": "tools/list", "params": map[string]any{}}, map[string]string{auth.APITokenHeader: testDesktopToken})
		if err != nil {
			estErrors <- err
			return
		}
		estDone <- code
	}()
	select {
	case <-estEntered:
	case code := <-estDone:
		t.Fatalf("estimate completed before evaluator entry: %d", code)
	case err := <-estErrors:
		t.Fatalf("estimate request: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("estimate did not enter evaluator")
	}

	// While /v1/estimate holds the slot, MCP tools/list MUST immediately return JSON-RPC -32000 (CodeServerBusy)!
	mcpReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`))
	mcpReq.Header.Set("Content-Type", "application/json")
	mcpReq.Header.Set("Authorization", "Bearer "+srv.MCPToken())
	mcpReq.Header.Set(mcp.HeaderSessionID, sid)
	mcpResp, err := client.Do(mcpReq)
	if err != nil {
		t.Fatalf("MCP tools/list: %v", err)
	}
	mcpBody, _ := io.ReadAll(mcpResp.Body)
	mcpResp.Body.Close()
	var rpcResp mcp.RPCResponse
	if err := json.Unmarshal(mcpBody, &rpcResp); err != nil {
		t.Fatalf("unmarshal MCP busy response: %v (%s)", err, mcpBody)
	}
	if rpcResp.Error == nil || rpcResp.Error.Code != mcp.CodeServerBusy {
		t.Fatalf("expected JSON-RPC -32000 CodeServerBusy when shared preflight semaphore full, got: %s", mcpBody)
	}

	// And a second HTTP POST /v1/estimate MUST immediately return HTTP 429 busy!
	busyResp, busyBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/estimate",
		map[string]any{"op": "tools/list", "params": map[string]any{}},
		map[string]string{auth.APITokenHeader: testDesktopToken},
	)
	if busyResp.StatusCode != http.StatusTooManyRequests || !strings.Contains(busyBody, `"busy"`) {
		t.Fatalf("expected 429 busy for concurrent /v1/estimate, got %d: %s", busyResp.StatusCode, busyBody)
	}

	releaseEstimate()
	select {
	case code := <-estDone:
		if code != http.StatusOK {
			t.Fatalf("expected initial /v1/estimate to finish 200, got %d", code)
		}
	case err := <-estErrors:
		t.Fatalf("estimate request: %v", err)
	case <-time.After(3 * time.Second):
		t.Fatal("estimate did not finish")
	}
}
