package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/mcp"
)

func mustParsePort(t *testing.T, portStr string) int {
	t.Helper()
	p, err := strconv.Atoi(portStr)
	if err != nil {
		t.Fatalf("parse port %q: %v", portStr, err)
	}
	return p
}

func doJSONString(t *testing.T, client *http.Client, method, target string, payload any, headers map[string]string) (*http.Response, string) {
	t.Helper()
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal payload: %v", err)
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, target, body)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, target, err)
	}
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	return resp, string(raw)
}

type stubPreflightEvaluator struct {
	mu             sync.Mutex
	lastAllowed    []string
	lastAllowedNil bool
	lastEstimate   jobs.EstimateRequest
	lastPrepare    jobs.PrepareRequest

	ops      []jobs.OperationSpec
	estimate func(ctx context.Context, req jobs.EstimateRequest) (*jobs.Estimate, error)
	prepare  func(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error)
}

func (f *stubPreflightEvaluator) recordAllowed(allowed []string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.lastAllowedNil = allowed == nil
	if allowed == nil {
		f.lastAllowed = nil
	} else {
		f.lastAllowed = append([]string{}, allowed...)
	}
}

func (f *stubPreflightEvaluator) ListOperations(_ context.Context, pctx jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	f.recordAllowed(pctx.Allowed)
	return f.ops, nil
}

func (f *stubPreflightEvaluator) DescribeOperation(_ context.Context, opName string, pctx jobs.PreflightContext) (*jobs.OperationDescription, error) {
	f.recordAllowed(pctx.Allowed)
	for _, op := range f.ops {
		if op.Op == opName {
			return &jobs.OperationDescription{
				Op: op.Op, Kind: op.Kind, Summary: op.Summary,
				Certification: op.Certification, Command: op.Command,
				Params: map[string]any{"type": "object"},
			}, nil
		}
	}
	return nil, &jobs.RequestError{Status: http.StatusNotFound, Code: "unknown_op", Message: fmt.Sprintf("No operation %q.", opName)}
}

func readyEstimate(params map[string]any) *jobs.Estimate {
	return &jobs.Estimate{
		Ready: true, Params: params, Diagnostics: []jobs.Diagnostic{}, Steps: []string{},
		Unknown: []string{}, Uncertainty: []string{},
	}
}

func (f *stubPreflightEvaluator) Estimate(ctx context.Context, req jobs.EstimateRequest) (*jobs.Estimate, error) {
	f.recordAllowed(req.Context.Allowed)
	f.mu.Lock()
	f.lastEstimate = req
	f.mu.Unlock()
	if f.estimate != nil {
		return f.estimate(ctx, req)
	}
	return readyEstimate(req.Params), nil
}

func (f *stubPreflightEvaluator) PrepareSubmission(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	f.recordAllowed(req.Context.Allowed)
	f.mu.Lock()
	f.lastPrepare = req
	f.mu.Unlock()
	if f.prepare != nil {
		return f.prepare(ctx, req)
	}
	kind := jobs.KindJob
	for _, op := range f.ops {
		if op.Op == req.Op {
			kind = op.Kind
			break
		}
	}
	outdir, _ := req.Params["outdir"].(string)
	var wf []string
	if outdir != "" {
		wf = []string{outdir}
	}
	return &jobs.PreparedSubmission{
		Op:           req.Op,
		Kind:         kind,
		Params:       req.Params,
		Outdir:       outdir,
		WriteFolders: wf,
	}, nil
}

func TestNativeOpsEstimateSubmitSSEAndHeaders(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	outDir := filepath.Join(allowedDir, "out")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatalf("write sample: %v", err)
	}
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatalf("mkdir out: %v", err)
	}

	var (
		mu             sync.Mutex
		workerRequests []jobs.WorkerRequest
	)
	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				mu.Lock()
				workerRequests = append(workerRequests, req)
				mu.Unlock()
				fmt.Fprintln(stdout, `{"event":"progress","stage":"running","step":"coverage","message":"sampling","fraction":0.5}`)
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"metrics":{"mean_depth":30.2}}}`)
				return 0
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{
			{
				Op:            "qc/coverage",
				ToolName:      "qc_coverage",
				Command:       "qc coverage",
				Kind:          jobs.KindQuery,
				Summary:       "Quick coverage estimate",
				Certification: "Tested",
			},
			{
				Op:            "call/small",
				ToolName:      "call_small",
				Command:       "call small",
				Kind:          jobs.KindJob,
				Summary:       "Call small variants",
				Certification: "Tested",
			},
		},
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   mgr,
		PreflightEvaluator: pf,
		SSEKeepalive:       50 * time.Millisecond,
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
	hdrs := map[string]string{auth.APITokenHeader: testDesktopToken}

	// 1. GET /v1/operations and GET /v1/ops return operation summaries.
	for _, route := range []string{"/v1/operations", "/v1/ops"} {
		resp, body := doJSONString(t, client, http.MethodGet, ts.URL+route, nil, hdrs)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status = %d: %s", route, resp.StatusCode, body)
		}
		if !strings.Contains(body, `"qc/coverage"`) || !strings.Contains(body, `"call/small"`) {
			t.Fatalf("GET %s missing ops: %s", route, body)
		}
	}

	// 2. GET /v1/ops/qc/coverage describes the operation.
	descResp, descBody := doJSONString(t, client, http.MethodGet, ts.URL+"/v1/ops/qc/coverage", nil, hdrs)
	if descResp.StatusCode != http.StatusOK || !strings.Contains(descBody, `"command":"qc coverage"`) {
		t.Fatalf("GET /v1/ops/qc/coverage = %d: %s", descResp.StatusCode, descBody)
	}

	var description any
	decoder := json.NewDecoder(strings.NewReader(descBody))
	decoder.UseNumber()
	if err := decoder.Decode(&description); err != nil {
		t.Fatalf("decode operation description: %v", err)
	}
	if err := validateAgainstSchemaDef(loadServerResponsesSchemaDefs(t), "OperationDescription", description); err != nil {
		t.Fatalf("GET /v1/ops/qc/coverage violates OperationDescription schema: %v", err)
	}

	// 3. POST /v1/estimate enforces offline network=off and forwards caller_checks=1.
	estResp, estBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/estimate?caller_checks=1",
		map[string]any{
			"op":     "call/small",
			"params": map[string]any{"input": inFile, "outdir": outDir, "network": "full"},
		}, hdrs)
	if estResp.StatusCode != http.StatusOK || !strings.Contains(estBody, `"ready":true`) {
		t.Fatalf("POST /v1/estimate = %d: %s", estResp.StatusCode, estBody)
	}
	pf.mu.Lock()
	gotEst := pf.lastEstimate
	pf.mu.Unlock()
	if !gotEst.CheckDependencies || !gotEst.CallerChecks || gotEst.Params["network"] != "off" {
		t.Fatalf("unexpected estimate request: %+v", gotEst)
	}

	// 4. POST /v1/ops/call/small with X-WGSE-Job-ID and X-WGSE-Origin -> NativeJobManager -> SSE completion!
	customID := "11111111-2222-4333-8444-555555555555"
	originHdr := url.PathEscape(`{"surface":"person","people":["Alice","\u202eSpoof","Bob"]}`)
	submitHdrs := map[string]string{
		auth.APITokenHeader: testDesktopToken,
		"X-WGSE-Job-ID":     customID,
		"X-WGSE-Origin":     originHdr,
	}
	subResp, subBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, submitHdrs)
	if subResp.StatusCode != http.StatusAccepted && subResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/ops/call/small = %d: %s", subResp.StatusCode, subBody)
	}
	if !strings.Contains(subBody, customID) {
		t.Fatalf("expected custom UUIDv4 %s in response: %s", customID, subBody)
	}

	// Verify origin people sanitized (bidi spoof dropped, Alice & Bob kept).
	snap, err := mgr.Get(customID)
	if err != nil {
		t.Fatalf("mgr.Get(%s): %v", customID, err)
	}
	if snap.Origin() == nil || snap.Origin().Surface != "person" || len(snap.Origin().People) != 2 || snap.Origin().People[0] != "Alice" || snap.Origin().People[1] != "Bob" {
		t.Fatalf("unexpected job origin: %+v", snap.Origin())
	}

	// Stream SSE events until terminal succeeded status.
	sseReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/"+customID+"/events", nil)
	sseReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	sseResp, err := client.Do(sseReq)
	if err != nil {
		t.Fatalf("GET events: %v", err)
	}
	defer sseResp.Body.Close()
	if sseResp.StatusCode != http.StatusOK {
		t.Fatalf("SSE status = %d", sseResp.StatusCode)
	}
	sseBytes, _ := io.ReadAll(sseResp.Body)
	if !strings.Contains(string(sseBytes), `"status":"succeeded"`) {
		t.Fatalf("SSE stream missing terminal succeeded event:\n%s", string(sseBytes))
	}

	// 5. Duplicate X-WGSE-Job-ID returns 409 job_id_in_use; invalid X-WGSE-Job-ID returns 400 invalid_job_id; invalid X-WGSE-Origin returns 400 usage.
	dupResp, dupBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Job-ID":     customID,
		})
	if dupResp.StatusCode != http.StatusConflict || !strings.Contains(dupBody, `"job_id_in_use"`) {
		t.Fatalf("expected 409 job_id_in_use, got %d: %s", dupResp.StatusCode, dupBody)
	}

	badIDResp, badIDBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Job-ID":     "not-a-uuid4",
		})
	if badIDResp.StatusCode != http.StatusBadRequest || !strings.Contains(badIDBody, `"invalid_job_id"`) {
		t.Fatalf("expected 400 invalid_job_id, got %d: %s", badIDResp.StatusCode, badIDBody)
	}

	badOrigResp, badOrigBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, map[string]string{
			auth.APITokenHeader: testDesktopToken,
			"X-WGSE-Origin":     url.PathEscape(`{"surface":"unknown_surface"}`),
		})
	if badOrigResp.StatusCode != http.StatusBadRequest || !strings.Contains(badOrigBody, `"usage"`) {
		t.Fatalf("expected 400 usage for invalid origin, got %d: %s", badOrigResp.StatusCode, badOrigBody)
	}

	// 6. ?wait=5 returns 200 OK directly once finished.
	waitResp, waitBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/qc/coverage?wait=5",
		map[string]any{"input": inFile}, hdrs)
	if waitResp.StatusCode != http.StatusOK || !strings.Contains(waitBody, `"status":"succeeded"`) {
		t.Fatalf("POST /v1/ops/qc/coverage?wait=5 = %d: %s", waitResp.StatusCode, waitBody)
	}
}

func TestNativeOpsOptionBRefusalsEmptyAllowedAndOnlineOnly409(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "cloud.bam")
	outDir := filepath.Join(allowedDir, "out")
	_ = os.WriteFile(inFile, []byte("bam"), 0o600)
	_ = os.MkdirAll(outDir, 0o755)

	var (
		mu             sync.Mutex
		lastApproved   []string
		spawnerTrigger int
	)
	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				mu.Lock()
				spawnerTrigger++
				lastApproved = append([]string{}, req.ApprovedOnlineOnly...)
				mu.Unlock()
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0
			})
		},
	}

	// Part A: Non-nil empty Allowed []string{} MUST fail closed with 403 path_not_allowed
	// and pass non-nil []string{} (not nil) to PreflightEvaluator.
	denyMgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager deny: %v", err)
	}
	defer denyMgr.Close(context.Background())

	denyPF := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{{Op: "call/small", ToolName: "call_small", Kind: jobs.KindJob}},
	}
	denySrv, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   denyMgr,
		PreflightEvaluator: denyPF,
	})
	if err != nil {
		t.Fatalf("New denySrv: %v", err)
	}
	defer denySrv.Close()
	denyTS := httptest.NewServer(denySrv.Handler())
	defer denyTS.Close()
	parsedDeny, _ := url.Parse(denyTS.URL)
	denySrv.SetListenPort(mustParsePort(t, parsedDeny.Port()))

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	hdrs := map[string]string{auth.APITokenHeader: testDesktopToken}

	resp, body := doJSONString(t, client, http.MethodPost, denyTS.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, hdrs)
	if resp.StatusCode != http.StatusForbidden || !strings.Contains(body, `"path_not_allowed"`) {
		t.Fatalf("expected 403 path_not_allowed on empty Allowed, got %d: %s", resp.StatusCode, body)
	}
	denyPF.mu.Lock()
	wasNil := denyPF.lastAllowedNil
	denyPF.mu.Unlock()
	if wasNil {
		t.Fatal("SECURITY REGRESSION: non-nil empty Allowed []string{} was converted to nil")
	}

	// Part B: Populated Allowed -> output_not_writable + online-only 409 approval flow.
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{{Op: "call/small", ToolName: "call_small", Kind: jobs.KindJob}},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			outdir, _ := req.Params["outdir"].(string)
			sub := &jobs.PreparedSubmission{
				Op:           req.Op,
				Kind:         jobs.KindJob,
				Params:       req.Params,
				Outdir:       outdir,
				WriteFolders: []string{outdir},
			}
			if inp, _ := req.Params["input"].(string); strings.HasSuffix(inp, "cloud.bam") {
				sub.OnlineOnlyFiles = []string{"cloud.bam"}
				sub.OnlineOnlyKeys = []string{inp}
			}
			return sub, nil
		},
	}

	srv, err := New(Config{
		APIToken:           testDesktopToken,
		NativeJobManager:   mgr,
		PreflightEvaluator: pf,
	})
	if err != nil {
		t.Fatalf("New srv: %v", err)
	}
	defer srv.Close()
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	parsed, _ := url.Parse(ts.URL)
	srv.SetListenPort(mustParsePort(t, parsed.Port()))

	// 1. Option B (#2616): output_not_writable (file-as-outdir and read-only dir on Unix).
	fileAsDir := filepath.Join(allowedDir, "file-not-dir")
	_ = os.WriteFile(fileAsDir, []byte("x"), 0o600)
	nwResp, nwBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": filepath.Join(allowedDir, "local.bam"), "outdir": fileAsDir}, hdrs)
	if nwResp.StatusCode != http.StatusForbidden || !strings.Contains(nwBody, `"output_not_writable"`) {
		t.Fatalf("expected 403 output_not_writable, got %d: %s", nwResp.StatusCode, nwBody)
	}
	if runtime.GOOS != "windows" {
		roDir := filepath.Join(allowedDir, "ro-out")
		_ = os.MkdirAll(roDir, 0o755)
		_ = os.Chmod(roDir, 0o500)
		defer os.Chmod(roDir, 0o700)
		roResp, roBody := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
			map[string]any{"input": filepath.Join(allowedDir, "local.bam"), "outdir": roDir}, hdrs)
		if roResp.StatusCode != http.StatusForbidden || !strings.Contains(roBody, `"output_not_writable"`) {
			t.Fatalf("expected 403 output_not_writable on roDir, got %d: %s", roResp.StatusCode, roBody)
		}
	}

	// 2. Online-only 409 without approval returns files + digest.
	c409Resp, c409Body := doJSONString(t, client, http.MethodPost, ts.URL+"/v1/ops/call/small",
		map[string]any{"input": inFile, "outdir": outDir}, hdrs)
	if c409Resp.StatusCode != http.StatusConflict {
		t.Fatalf("expected 409 file_online_only, got %d: %s", c409Resp.StatusCode, c409Body)
	}
	var conflictDoc struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
		OnlineOnly struct {
			Files      []string `json:"files"`
			References []string `json:"references"`
			Digest     string   `json:"digest"`
		} `json:"online_only"`
	}
	if err := json.Unmarshal([]byte(c409Body), &conflictDoc); err != nil {
		t.Fatalf("unmarshal 409 body: %v (%s)", err, c409Body)
	}
	if conflictDoc.Error.Code != "file_online_only" || len(conflictDoc.OnlineOnly.Files) != 1 || conflictDoc.OnlineOnly.Digest == "" {
		t.Fatalf("unexpected 409 payload: %+v", conflictDoc)
	}

	// 3. Online-only with wrong digest -> 409 again with "changed" wording.
	badDigResp, badDigBody := doJSONString(t, client, http.MethodPost,
		ts.URL+"/v1/ops/call/small?allow_online_only=1&online_only_digest="+strings.Repeat("a", 64),
		map[string]any{"input": inFile, "outdir": outDir}, hdrs)
	if badDigResp.StatusCode != http.StatusConflict || !strings.Contains(badDigBody, "changed since they were approved") {
		t.Fatalf("expected 409 changed on bad digest, got %d: %s", badDigResp.StatusCode, badDigBody)
	}

	// 4. Online-only with exact digest -> succeeds and forwards approved_online_only to worker!
	okResp, okBody := doJSONString(t, client, http.MethodPost,
		ts.URL+"/v1/ops/call/small?wait=5&allow_online_only=1&online_only_digest="+conflictDoc.OnlineOnly.Digest,
		map[string]any{"input": inFile, "outdir": outDir}, hdrs)
	if okResp.StatusCode != http.StatusOK || !strings.Contains(okBody, `"status":"succeeded"`) {
		t.Fatalf("expected 200 succeeded with valid online_only_digest, got %d: %s", okResp.StatusCode, okBody)
	}
	mu.Lock()
	gotApproved := append([]string{}, lastApproved...)
	gotRuns := spawnerTrigger
	mu.Unlock()
	if gotRuns != 1 || len(gotApproved) != 1 || gotApproved[0] != inFile {
		t.Fatalf("expected worker to run once with approved_online_only=[%s], got runs=%d approved=%v", inFile, gotRuns, gotApproved)
	}
}

func TestNativeOpsAndMCPHTTPAuthOriginRemoteGatingAndJSONRPC(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	_ = os.WriteFile(inFile, []byte("bam"), 0o600)

	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"metrics":{"reads":42}}}`)
				return 0
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &stubPreflightEvaluator{
		ops: []jobs.OperationSpec{
			{
				Op:            "qc/coverage",
				ToolName:      "qc_coverage",
				Kind:          jobs.KindQuery,
				Summary:       "Quick coverage",
				Certification: "tested",
			},
		},
	}

	fastCrypto := fastTestPasswordCrypto()
	pwHash, err := fastCrypto.HashPassword("remote-pass-123")
	if err != nil {
		t.Fatalf("HashPassword: %v", err)
	}
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: pwHash,
		PasswordCrypto:     &fastCrypto,
		NativeJobManager:   mgr,
		PreflightEvaluator: pf,
		MCPEnabled:         true,
		MCPAllowJobs:       false,
		CLIVersion:         "4.0.0-test",
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	parsed, _ := url.Parse(ts.URL)
	port := mustParsePort(t, parsed.Port())
	srv.SetListenPort(port)

	client := &http.Client{Transport: &http.Transport{DisableKeepAlives: true}}
	mcpToken := srv.MCPToken()
	if mcpToken == "" || mcpToken == testDesktopToken {
		t.Fatalf("expected dedicated MCP token distinct from desktop APIToken, got %q", mcpToken)
	}

	// 1. Missing/wrong/desktop Bearer token on /mcp -> 401 with WWW-Authenticate: Bearer.
	unauthReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	unauthReq.Header.Set("Content-Type", "application/json")
	unauthResp, err := client.Do(unauthReq)
	if err != nil {
		t.Fatalf("unauth /mcp: %v", err)
	}
	_, _ = io.Copy(io.Discard, unauthResp.Body)
	unauthResp.Body.Close()
	if unauthResp.StatusCode != http.StatusUnauthorized || unauthResp.Header.Get("WWW-Authenticate") != "Bearer" {
		t.Fatalf("expected 401 + WWW-Authenticate: Bearer, got %d (%q)", unauthResp.StatusCode, unauthResp.Header.Get("WWW-Authenticate"))
	}

	desktopOnMCPReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	desktopOnMCPReq.Header.Set("Content-Type", "application/json")
	desktopOnMCPReq.Header.Set("Authorization", "Bearer "+testDesktopToken)
	desktopOnMCPResp, err := client.Do(desktopOnMCPReq)
	if err != nil {
		t.Fatalf("desktop token on /mcp: %v", err)
	}
	_, _ = io.Copy(io.Discard, desktopOnMCPResp.Body)
	desktopOnMCPResp.Body.Close()
	if desktopOnMCPResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: desktop APIToken must be rejected on /mcp, got %d", desktopOnMCPResp.StatusCode)
	}

	// MCP token MUST be rejected by desktop API routes!
	mcpOnDesktopReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs", nil)
	mcpOnDesktopReq.Header.Set(auth.APITokenHeader, mcpToken)
	mcpOnDesktopResp, err := client.Do(mcpOnDesktopReq)
	if err != nil {
		t.Fatalf("mcp token on desktop route: %v", err)
	}
	_, _ = io.Copy(io.Discard, mcpOnDesktopResp.Body)
	mcpOnDesktopResp.Body.Close()
	if mcpOnDesktopResp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("SECURITY REGRESSION: MCP token must be rejected on desktop /v1/jobs, got %d", mcpOnDesktopResp.StatusCode)
	}

	// 2. Cross-origin Origin rejected with 403 bad_origin.
	badOriginReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	badOriginReq.Header.Set("Content-Type", "application/json")
	badOriginReq.Header.Set("Authorization", "Bearer "+mcpToken)
	badOriginReq.Header.Set("Origin", "https://evil.example")
	badOriginResp, err := client.Do(badOriginReq)
	if err != nil {
		t.Fatalf("bad-origin request: %v", err)
	}
	badOriginBody, _ := io.ReadAll(badOriginResp.Body)
	badOriginResp.Body.Close()
	if badOriginResp.StatusCode != http.StatusForbidden || !strings.Contains(string(badOriginBody), `"bad_origin"`) {
		t.Fatalf("expected 403 bad_origin, got %d: %s", badOriginResp.StatusCode, badOriginBody)
	}

	// 3. DNS-rebinding Host and Forwarded headers rejected with 403 bad_host.
	badHostReq := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://evil.example:%d/mcp", port), strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	badHostReq.RemoteAddr = "127.0.0.1:54321"
	badHostReq.Header.Set("Content-Type", "application/json")
	badHostReq.Header.Set("Authorization", "Bearer "+mcpToken)
	badHostRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(badHostRec, auth.WithLocalPort(badHostReq, port))
	if badHostRec.Code != http.StatusForbidden || !strings.Contains(badHostRec.Body.String(), `"bad_host"`) {
		t.Fatalf("expected 403 bad_host for DNS rebinding, got %d: %s", badHostRec.Code, badHostRec.Body.String())
	}

	fwdReq := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/mcp", port), strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	fwdReq.RemoteAddr = "127.0.0.1:54321"
	fwdReq.Header.Set("Content-Type", "application/json")
	fwdReq.Header.Set("Authorization", "Bearer "+mcpToken)
	fwdReq.Header.Set("X-Forwarded-For", "203.0.113.5")
	fwdRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(fwdRec, auth.WithLocalPort(fwdReq, port))
	if fwdRec.Code != http.StatusForbidden || !strings.Contains(fwdRec.Body.String(), `"bad_host"`) {
		t.Fatalf("expected 403 bad_host for forwarded /mcp, got %d: %s", fwdRec.Code, fwdRec.Body.String())
	}

	// Duplicate Authorization header -> 400 bad_headers.
	dupHdrReq := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/mcp", port), strings.NewReader(`{}`))
	dupHdrReq.RemoteAddr = "127.0.0.1:54321"
	dupHdrReq.Header.Add("Authorization", "Bearer "+mcpToken)
	dupHdrReq.Header.Add("Authorization", "Bearer "+mcpToken)
	dupHdrRec := httptest.NewRecorder()
	srv.Handler().ServeHTTP(dupHdrRec, auth.WithLocalPort(dupHdrReq, port))
	if dupHdrRec.Code != http.StatusBadRequest || !strings.Contains(dupHdrRec.Body.String(), `"bad_headers"`) {
		t.Fatalf("expected 400 bad_headers, got %d: %s", dupHdrRec.Code, dupHdrRec.Body.String())
	}

	// 4. Remote listener requests are blocked on /mcp, /v1/operations, /v1/estimate, and /v1/ops/*.
	for _, tc := range []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodPost, "/mcp", `{"jsonrpc":"2.0","id":1,"method":"initialize"}`},
		{http.MethodGet, "/v1/operations", ""},
		{http.MethodPost, "/v1/estimate", `{"op":"qc/coverage","params":{}}`},
		{http.MethodPost, "/v1/ops/qc/coverage", `{}`},
	} {
		req := auth.WithRemoteListener(httptest.NewRequest(tc.method, fmt.Sprintf("http://127.0.0.1:%d%s", port, tc.path), strings.NewReader(tc.body)))
		req.RemoteAddr = "192.0.2.10:55555"
		if tc.method == http.MethodPost {
			req.Header.Set("Content-Type", "application/json")
		}
		req.Header.Set("Authorization", "Bearer "+mcpToken)
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		rec := httptest.NewRecorder()
		srv.Handler().ServeHTTP(rec, auth.WithLocalPort(req, port))
		if rec.Code != http.StatusForbidden && rec.Code != http.StatusUnauthorized {
			t.Fatalf("remote listener %s %s expected 401/403, got %d: %s", tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}

	// 5. Full authorized MCP HTTP flow: initialize -> notifications/initialized -> tools/list -> tools/call -> malformed JSON-RPC errors.
	doMCP := func(sessionID, payload string) (*http.Response, string) {
		req, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(payload))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+mcpToken)
		req.Header.Set("Origin", fmt.Sprintf("http://127.0.0.1:%d", port))
		if sessionID != "" {
			req.Header.Set(mcp.HeaderSessionID, sessionID)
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
	if initResp.StatusCode != http.StatusOK || !strings.Contains(initBody, `"version":"4.0.0-test"`) {
		t.Fatalf("initialize failed: %d %s", initResp.StatusCode, initBody)
	}
	sid := initResp.Header.Get(mcp.HeaderSessionID)
	if sid == "" {
		t.Fatal("missing Mcp-Session-Id")
	}

	nResp, _ := doMCP(sid, `{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	if nResp.StatusCode != http.StatusAccepted {
		t.Fatalf("notifications/initialized status = %d", nResp.StatusCode)
	}

	listResp, listBody := doMCP(sid, `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`)
	if listResp.StatusCode != http.StatusOK || !strings.Contains(listBody, `"qc_coverage"`) {
		t.Fatalf("tools/list failed: %d %s", listResp.StatusCode, listBody)
	}

	callResp, callBody := doMCP(sid, fmt.Sprintf(`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"qc_coverage","arguments":{"input":%q}}}`, inFile))
	if callResp.StatusCode != http.StatusOK || !strings.Contains(callBody, `"isError":false`) || !strings.Contains(callBody, `"reads":42`) {
		t.Fatalf("tools/call failed: %d %s", callResp.StatusCode, callBody)
	}

	// Malformed JSON -> -32700; unknown method -> -32601.
	parseResp, parseBody := doMCP(sid, `{bad`)
	if parseResp.StatusCode != http.StatusBadRequest || !strings.Contains(parseBody, `-32700`) {
		t.Fatalf("expected 400/-32700, got %d %s", parseResp.StatusCode, parseBody)
	}
	unkResp, unkBody := doMCP(sid, `{"jsonrpc":"2.0","id":4,"method":"nope"}`)
	if unkResp.StatusCode != http.StatusOK || !strings.Contains(unkBody, `-32601`) {
		t.Fatalf("expected 200/-32601, got %d %s", unkResp.StatusCode, unkBody)
	}

	// Verify disabled MCP returns 404.
	noMCPSrv, err := New(Config{APIToken: testDesktopToken})
	if err != nil {
		t.Fatalf("New noMCPSrv: %v", err)
	}
	defer noMCPSrv.Close()
	noMCPReq := httptest.NewRequest(http.MethodPost, fmt.Sprintf("http://127.0.0.1:%d/mcp", port), strings.NewReader(`{}`))
	noMCPReq.RemoteAddr = "127.0.0.1:54321"
	noMCPRec := httptest.NewRecorder()
	noMCPSrv.Handler().ServeHTTP(noMCPRec, auth.WithLocalPort(noMCPReq, port))
	if noMCPRec.Code != http.StatusNotFound {
		t.Fatalf("expected 404 when MCP disabled, got %d", noMCPRec.Code)
	}
}
