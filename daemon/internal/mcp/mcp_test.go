package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

type mcpFakeWorker struct {
	mu       sync.Mutex
	inR      *io.PipeReader
	inW      *io.PipeWriter
	outR     *io.PipeReader
	outW     *io.PipeWriter
	doneCh   chan struct{}
	termCh   chan struct{}
	exitCode int
	run      func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int
}

func newMCPFakeWorker(run func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int) *mcpFakeWorker {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	w := &mcpFakeWorker{
		inR:    inR,
		inW:    inW,
		outR:   outR,
		outW:   outW,
		doneCh: make(chan struct{}),
		termCh: make(chan struct{}),
		run:    run,
	}
	go func() {
		defer close(w.doneCh)
		defer w.outW.Close()
		defer w.inR.Close()
		br := bufio.NewReader(w.inR)
		line, err := br.ReadBytes('\n')
		if err != nil {
			w.mu.Lock()
			w.exitCode = 130
			w.mu.Unlock()
			return
		}
		var req jobs.WorkerRequest
		if err := json.Unmarshal(line, &req); err != nil {
			w.mu.Lock()
			w.exitCode = 2
			w.mu.Unlock()
			return
		}
		code := w.run(req, br, w.outW, w.termCh)
		w.mu.Lock()
		w.exitCode = code
		w.mu.Unlock()
	}()
	return w
}

func (w *mcpFakeWorker) PID() int              { return 51515 }
func (w *mcpFakeWorker) Stdin() io.WriteCloser { return w.inW }
func (w *mcpFakeWorker) Stdout() io.ReadCloser { return w.outR }
func (w *mcpFakeWorker) Wait() (int, string, error) {
	<-w.doneCh
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.exitCode, "", nil
}
func (w *mcpFakeWorker) Terminate(_ context.Context, _ time.Duration) error {
	w.mu.Lock()
	select {
	case <-w.termCh:
	default:
		close(w.termCh)
	}
	w.mu.Unlock()
	_ = w.inW.Close()
	<-w.doneCh
	return nil
}

type mcpFakeSpawner struct {
	handler func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess
}

func (s *mcpFakeSpawner) Spawn(_ context.Context, spec jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	return s.handler(spec), nil
}

type fakePreflight struct {
	ops     []jobs.OperationSpec
	lookups []jobs.LookupSpec
	prepare func(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error)
	lookup  func(ctx context.Context, name string, args map[string]any, pctx jobs.PreflightContext) (jobs.LookupResult, error)
}

func (f *fakePreflight) ListOperations(_ context.Context, _ jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return f.ops, nil
}
func (f *fakePreflight) DescribeOperation(_ context.Context, opName string, _ jobs.PreflightContext) (*jobs.OperationDescription, error) {
	return &jobs.OperationDescription{Op: opName, Kind: jobs.KindJob, Certification: "Tested", Params: map[string]any{}}, nil
}
func (f *fakePreflight) Estimate(_ context.Context, _ jobs.EstimateRequest) (*jobs.Estimate, error) {
	return &jobs.Estimate{Ready: true, Params: map[string]any{}, Diagnostics: []jobs.Diagnostic{}, Steps: []string{}, Unknown: []string{}, Uncertainty: []string{}}, nil
}
func (f *fakePreflight) PrepareSubmission(ctx context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	if f.prepare != nil {
		return f.prepare(ctx, req)
	}
	outdir, _ := req.Params["outdir"].(string)
	var wf []string
	if outdir != "" {
		wf = []string{outdir}
	}
	return &jobs.PreparedSubmission{
		Op:           req.Op,
		Kind:         jobs.KindJob,
		Params:       req.Params,
		Outdir:       outdir,
		WriteFolders: wf,
	}, nil
}
func (f *fakePreflight) ListLookups(_ context.Context, _ jobs.PreflightContext) ([]jobs.LookupSpec, error) {
	return f.lookups, nil
}
func (f *fakePreflight) RunLookup(ctx context.Context, name string, args map[string]any, pctx jobs.PreflightContext) (jobs.LookupResult, error) {
	if f.lookup != nil {
		return f.lookup(ctx, name, args, pctx)
	}
	return jobs.LookupDocument{"schema": "wgsextract.result/1", "lookup": name}, nil
}

func postMCP(t *testing.T, h *Handler, sessionID string, body string) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	if sessionID != "" {
		req.Header.Set(HeaderSessionID, sessionID)
	}
	rec := httptest.NewRecorder()
	h.HandleHTTP(rec, req)
	return rec
}

func TestMCPLifecycleInitializeToolsListAndToolsCall(t *testing.T) {
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	outDir := filepath.Join(allowedDir, "out")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatalf("write sample: %v", err)
	}
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatalf("mkdir out: %v", err)
	}

	releaseJob := make(chan struct{})
	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				if req.Op == "qc/coverage" {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"metrics":{"mean_depth":31.5}}}`)
					return 0
				}
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				select {
				case <-releaseJob:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"outputs":[{"path":"/out/done.vcf.gz"}]}}`)
					return 0
				case <-cancelCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
					return 130
				case <-termCh:
					return 137
				}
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

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{
			{
				Op:            "qc/coverage",
				ToolName:      "qc_coverage",
				Kind:          jobs.KindQuery,
				Summary:       "Quick coverage",
				Certification: "tested",
			},
			{
				Op:            "call/small",
				ToolName:      "call_small",
				Kind:          jobs.KindJob,
				Summary:       "Call small variants",
				Certification: "tested",
			},
			{
				Op:            "bam/remove-source",
				ToolName:      "bam_remove_source",
				Kind:          jobs.KindJob,
				Summary:       "Remove source BAM",
				Certification: "tested",
				Destructive:   true,
				Deletes:       true,
			},
		},
		lookups: []jobs.LookupSpec{
			{Name: "read_manifest", Route: "manifest", Summary: "Read a result manifest"},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			kind := jobs.KindJob
			if req.Op == "qc/coverage" {
				kind = jobs.KindQuery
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
		},
	}

	// 1. Read-only mode (AllowJobs: false): hides job ops and cancel_job, serves query ops + lookups.
	roHandler := NewHandler(Config{
		Manager:   mgr,
		Preflight: pf,
		AllowJobs: false,
		Version:   "1.2.3",
	})
	defer roHandler.Close()

	initRec := postMCP(t, roHandler, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}`)
	if initRec.Code != http.StatusOK {
		t.Fatalf("initialize status = %d: %s", initRec.Code, initRec.Body.String())
	}
	sid := initRec.Header().Get(HeaderSessionID)
	if sid == "" {
		t.Fatal("expected Mcp-Session-Id header on initialize")
	}
	if gotProto := initRec.Header().Get(HeaderProtocolVersion); gotProto != "2025-06-18" {
		t.Fatalf("expected negotiated protocol 2025-06-18, got %q", gotProto)
	}

	notifRec := postMCP(t, roHandler, sid, `{"jsonrpc":"2.0","method":"notifications/initialized"}`)
	if notifRec.Code != http.StatusAccepted {
		t.Fatalf("notifications/initialized status = %d", notifRec.Code)
	}

	pingRec := postMCP(t, roHandler, sid, `{"jsonrpc":"2.0","id":"p1","method":"ping"}`)
	if pingRec.Code != http.StatusOK || !strings.Contains(pingRec.Body.String(), `"result":{}`) {
		t.Fatalf("ping response unexpected: %d %s", pingRec.Code, pingRec.Body.String())
	}

	listRec := postMCP(t, roHandler, sid, `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`)
	var listEnv struct {
		Result struct {
			Tools []Tool `json:"tools"`
		} `json:"result"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &listEnv); err != nil {
		t.Fatalf("unmarshal tools/list: %v", err)
	}
	toolNames := make(map[string]bool)
	for _, tl := range listEnv.Result.Tools {
		toolNames[tl.Name] = true
	}
	if !toolNames["qc_coverage"] || !toolNames["read_manifest"] || !toolNames["list_jobs"] || !toolNames["job_status"] {
		t.Fatalf("read-only tools/list missing expected tools: %+v", toolNames)
	}
	if toolNames["call_small"] || toolNames["cancel_job"] || toolNames["bam_remove_source"] {
		t.Fatalf("read-only tools/list leaked mutating/destructive tools: %+v", toolNames)
	}

	// Calling a job tool in read-only mode returns JSON-RPC -32602.
	roCallJob := postMCP(t, roHandler, sid, fmt.Sprintf(`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"call_small","arguments":{"input":%q,"outdir":%q}}}`, inFile, outDir))
	var errResp RPCResponse
	_ = json.Unmarshal(roCallJob.Body.Bytes(), &errResp)
	if errResp.Error == nil || errResp.Error.Code != CodeInvalidParams {
		t.Fatalf("expected -32602 for job tool in read-only mode, got %s", roCallJob.Body.String())
	}

	// Calling query tool runs to completion and returns structuredContent with isError=false.
	qCall := postMCP(t, roHandler, sid, fmt.Sprintf(`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"qc_coverage","arguments":{"input":%q}}}`, inFile))
	var qResp struct {
		Result CallToolResult `json:"result"`
	}
	if err := json.Unmarshal(qCall.Body.Bytes(), &qResp); err != nil {
		t.Fatalf("unmarshal query call: %v", err)
	}
	if qResp.Result.IsError {
		t.Fatalf("expected query tool isError=false, got %s", qCall.Body.String())
	}
	if len(qResp.Result.Content) != 1 || !strings.Contains(qResp.Result.Content[0].Text, `"status":"succeeded"`) {
		t.Fatalf("unexpected query tool result: %s", qCall.Body.String())
	}

	// Calling lookup tool works for an allowed path.
	manifestPath := filepath.Join(allowedDir, "x.manifest.json")
	lkCall := postMCP(t, roHandler, sid, fmt.Sprintf(`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"read_manifest","arguments":{"path":%q}}}`, manifestPath))
	if !strings.Contains(lkCall.Body.String(), `"lookup":"read_manifest"`) {
		t.Fatalf("unexpected lookup result: %s", lkCall.Body.String())
	}

	// 2. AllowJobs=true mode: offers call_small and cancel_job, still hides deletes op when AllowDestructive=false.
	rwHandler := NewHandler(Config{
		Manager:          mgr,
		Preflight:        pf,
		AllowJobs:        true,
		AllowDestructive: false,
	})
	defer rwHandler.Close()

	rwInit := postMCP(t, rwHandler, "", `{"jsonrpc":"2.0","id":10,"method":"initialize","params":{"protocolVersion":"9999-01-01"}}`)
	if got := rwInit.Header().Get(HeaderProtocolVersion); got != ProtocolVersions[0] {
		t.Fatalf("expected fallback to newest protocol %s, got %q", ProtocolVersions[0], got)
	}
	rwSID := rwInit.Header().Get(HeaderSessionID)

	// Start async job tool call.
	jobCall := postMCP(t, rwHandler, rwSID, fmt.Sprintf(`{"jsonrpc":"2.0","id":11,"method":"tools/call","params":{"name":"call_small","arguments":{"input":%q,"outdir":%q}}}`, inFile, outDir))
	var jobCallEnv struct {
		Result struct {
			IsError           bool           `json:"isError"`
			StructuredContent map[string]any `json:"structuredContent"`
		} `json:"result"`
	}
	if err := json.Unmarshal(jobCall.Body.Bytes(), &jobCallEnv); err != nil {
		t.Fatalf("unmarshal job call: %v", err)
	}
	if jobCallEnv.Result.IsError {
		t.Fatalf("expected job call isError=false, got %s", jobCall.Body.String())
	}
	jobID, _ := jobCallEnv.Result.StructuredContent["id"].(string)
	if jobID == "" {
		t.Fatalf("missing job id in %s", jobCall.Body.String())
	}

	// list_jobs includes the started job.
	ljRec := postMCP(t, rwHandler, rwSID, `{"jsonrpc":"2.0","id":12,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
	if !strings.Contains(ljRec.Body.String(), jobID) {
		t.Fatalf("list_jobs missing %s: %s", jobID, ljRec.Body.String())
	}

	// Release job and follow with job_status wait_seconds.
	close(releaseJob)
	stRec := postMCP(t, rwHandler, rwSID, fmt.Sprintf(`{"jsonrpc":"2.0","id":13,"method":"tools/call","params":{"name":"job_status","arguments":{"job_id":%q,"wait_seconds":5}}}`, jobID))
	if !strings.Contains(stRec.Body.String(), `"status":"succeeded"`) {
		t.Fatalf("expected job_status succeeded, got %s", stRec.Body.String())
	}

	// Option B (#2616) path_not_allowed and output_not_writable returned as structured isError=true results.
	outside := t.TempDir()
	outsideCall := postMCP(t, rwHandler, rwSID, fmt.Sprintf(`{"jsonrpc":"2.0","id":14,"method":"tools/call","params":{"name":"call_small","arguments":{"input":%q,"outdir":%q}}}`, filepath.Join(outside, "evil.bam"), filepath.Join(outside, "out")))
	if !strings.Contains(outsideCall.Body.String(), `"isError":true`) || !strings.Contains(outsideCall.Body.String(), `"path_not_allowed"`) {
		t.Fatalf("expected structured path_not_allowed tool error, got %s", outsideCall.Body.String())
	}
	if runtime.GOOS != "windows" {
		roDir := filepath.Join(allowedDir, "ro")
		_ = os.MkdirAll(roDir, 0o755)
		_ = os.Chmod(roDir, 0o500)
		defer os.Chmod(roDir, 0o700)
		roCall := postMCP(t, rwHandler, rwSID, fmt.Sprintf(`{"jsonrpc":"2.0","id":15,"method":"tools/call","params":{"name":"call_small","arguments":{"input":%q,"outdir":%q}}}`, inFile, roDir))
		if !strings.Contains(roCall.Body.String(), `"isError":true`) || !strings.Contains(roCall.Body.String(), `"output_not_writable"`) {
			t.Fatalf("expected structured output_not_writable tool error, got %s", roCall.Body.String())
		}
	}

	// DELETE /mcp terminates session; subsequent call gets 404.
	delReq := httptest.NewRequest(http.MethodDelete, "/mcp", nil)
	delReq.Header.Set(HeaderSessionID, rwSID)
	delRec := httptest.NewRecorder()
	rwHandler.HandleHTTP(delRec, delReq)
	if delRec.Code != http.StatusNoContent {
		t.Fatalf("DELETE /mcp status = %d", delRec.Code)
	}
	afterDel := postMCP(t, rwHandler, rwSID, `{"jsonrpc":"2.0","id":16,"method":"ping"}`)
	if afterDel.Code != http.StatusNotFound {
		t.Fatalf("expected 404 after session DELETE, got %d", afterDel.Code)
	}
}

func TestMCPJSONRPCErrorCodesLimitsAndCancellation(t *testing.T) {
	started := make(chan struct{}, 1)
	cancelled := make(chan struct{}, 1)
	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				select {
				case started <- struct{}{}:
				default:
				}
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				select {
				case <-cancelCh:
					select {
					case cancelled <- struct{}{}:
					default:
					}
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
					return 130
				case <-termCh:
					return 137
				}
			})
		},
	}

	allowedDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{
			{Op: "info/slow", ToolName: "info_slow", Kind: jobs.KindQuery, Summary: "Slow query"},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
		},
	}

	h := NewHandler(Config{
		Manager:            mgr,
		Preflight:          pf,
		MaxConcurrentCalls: 1,
		MaxBodyBytes:       512,
	})
	defer h.Close()

	// Method not allowed (GET).
	getRec := httptest.NewRecorder()
	h.HandleHTTP(getRec, httptest.NewRequest(http.MethodGet, "/mcp", nil))
	if getRec.Code != http.StatusMethodNotAllowed || getRec.Header().Get("Allow") != "POST, DELETE" {
		t.Fatalf("GET /mcp status=%d Allow=%q", getRec.Code, getRec.Header().Get("Allow"))
	}

	// Non-JSON content type -> 415.
	ctReq := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(`{}`))
	ctReq.Header.Set("Content-Type", "text/plain")
	ctRec := httptest.NewRecorder()
	h.HandleHTTP(ctRec, ctReq)
	if ctRec.Code != http.StatusUnsupportedMediaType {
		t.Fatalf("expected 415 for text/plain, got %d", ctRec.Code)
	}

	// Oversized body -> 413.
	bigRec := postMCP(t, h, "", string(bytes.Repeat([]byte("a"), 600)))
	if bigRec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("expected 413 for oversized body, got %d", bigRec.Code)
	}

	// Malformed JSON -> -32700.
	parseRec := postMCP(t, h, "", `{not json`)
	var rpcErr RPCResponse
	_ = json.Unmarshal(parseRec.Body.Bytes(), &rpcErr)
	if parseRec.Code != http.StatusBadRequest || rpcErr.Error == nil || rpcErr.Error.Code != CodeParseError {
		t.Fatalf("expected 400/-32700, got %d %s", parseRec.Code, parseRec.Body.String())
	}

	// Invalid request (bad jsonrpc, null id, bool id) -> -32600.
	for _, body := range []string{
		`{"jsonrpc":"1.0","id":1,"method":"ping"}`,
		`{"jsonrpc":"2.0","id":null,"method":"ping"}`,
		`{"jsonrpc":"2.0","id":true,"method":"ping"}`,
		`{"jsonrpc":"2.0","id":1}`,
	} {
		rec := postMCP(t, h, "", body)
		var resp RPCResponse
		_ = json.Unmarshal(rec.Body.Bytes(), &resp)
		if rec.Code != http.StatusBadRequest || resp.Error == nil || resp.Error.Code != CodeInvalidRequest {
			t.Fatalf("body %s: expected 400/-32600, got %d %s", body, rec.Code, rec.Body.String())
		}
	}

	// Missing Mcp-Session-Id on non-initialize -> 400.
	noSessRec := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"ping"}`)
	if noSessRec.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for missing session, got %d", noSessRec.Code)
	}

	// Initialize session.
	initRec := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`)
	sid := initRec.Header().Get(HeaderSessionID)

	// Unknown method -> -32601.
	unkRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","id":2,"method":"bogus/method"}`)
	var unkResp RPCResponse
	_ = json.Unmarshal(unkRec.Body.Bytes(), &unkResp)
	if unkResp.Error == nil || unkResp.Error.Code != CodeMethodNotFound {
		t.Fatalf("expected -32601, got %s", unkRec.Body.String())
	}

	// Invalid params (non-object params, non-object arguments, unknown tool) -> -32602.
	for _, body := range []string{
		`{"jsonrpc":"2.0","id":3,"method":"tools/list","params":[1,2]}`,
		`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"list_jobs","arguments":"nope"}}`,
		`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"does_not_exist","arguments":{}}}`,
	} {
		rec := postMCP(t, h, sid, body)
		var resp RPCResponse
		_ = json.Unmarshal(rec.Body.Bytes(), &resp)
		if resp.Error == nil || resp.Error.Code != CodeInvalidParams {
			t.Fatalf("body %s: expected -32602, got %s", body, rec.Body.String())
		}
	}

	// Concurrency limit (-32000) + notifications/cancelled cancelling active query job.
	callDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		callDone <- postMCP(t, h, sid, `{"jsonrpc":"2.0","id":99,"method":"tools/call","params":{"name":"info_slow","arguments":{}}}`)
	}()
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for slow query worker to start")
	}

	// Second concurrent call hits MaxConcurrentCalls=1 -> -32000 Server busy.
	busyRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","id":100,"method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
	var busyResp RPCResponse
	_ = json.Unmarshal(busyRec.Body.Bytes(), &busyResp)
	if busyResp.Error == nil || busyResp.Error.Code != CodeServerBusy {
		t.Fatalf("expected -32000 Server busy, got %s", busyRec.Body.String())
	}

	// Cancel call 99 via notifications/cancelled.
	cancelNotif := postMCP(t, h, sid, `{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":99}}`)
	if cancelNotif.Code != http.StatusAccepted {
		t.Fatalf("notifications/cancelled status = %d", cancelNotif.Code)
	}
	select {
	case <-cancelled:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for worker cancellation via notifications/cancelled")
	}
	select {
	case <-callDone:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for cancelled tools/call handler to return")
	}
}

type syncSSEWriter struct {
	mu          sync.Mutex
	header      http.Header
	code        int
	buf         bytes.Buffer
	onFirstData func()
	fired       bool
}

func newSyncSSEWriter(onFirstData func()) *syncSSEWriter {
	return &syncSSEWriter{
		header:      make(http.Header),
		onFirstData: onFirstData,
	}
}

func (w *syncSSEWriter) Header() http.Header {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.header
}

func (w *syncSSEWriter) WriteHeader(code int) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.code == 0 {
		w.code = code
	}
}

func (w *syncSSEWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	if w.code == 0 {
		w.code = http.StatusOK
	}
	n, err := w.buf.Write(p)
	shouldFire := !w.fired && bytes.Contains(w.buf.Bytes(), []byte("halfway"))
	if shouldFire {
		w.fired = true
	}
	cb := w.onFirstData
	w.mu.Unlock()
	if shouldFire && cb != nil {
		cb()
	}
	return n, err
}

func (w *syncSSEWriter) Flush() {}

func (w *syncSSEWriter) snapshot() (int, string, string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.code, w.header.Get("Content-Type"), w.buf.String()
}

// TestInterleavingMCPSessionRegistryEvictionDeleteAndClose verifies that active tool
// calls pin their MCP session against MaxSessions LRU eviction, concurrent duplicate IDs
// are rejected, DELETE /mcp cancels active session jobs without racing concurrent calls,
// and Handler.Close() cancels remaining active calls and restores activeCount to 0 (#2294).
func TestInterleavingMCPSessionRegistryEvictionDeleteAndClose(t *testing.T) {
	workerStarted := make(chan string, 4)
	workerCancelled := make(chan string, 4)

	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(_ jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				workerStarted <- spec.JobID
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				select {
				case <-cancelCh:
					workerCancelled <- spec.JobID
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
					return 130
				case <-termCh:
					workerCancelled <- spec.JobID
					return 137
				}
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: t.TempDir(),
		Allowed:  []string{},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	var clockMu sync.Mutex
	curTime := time.Date(2026, 5, 1, 12, 0, 0, 0, time.UTC)
	nextNow := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		curTime = curTime.Add(time.Second)
		return curTime
	}

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{{Op: "info/hold", ToolName: "info_hold", Kind: jobs.KindQuery}},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
		},
	}
	h := NewHandler(Config{
		Manager:            mgr,
		Preflight:          pf,
		AllowJobs:          false,
		MaxSessions:        2,
		MaxConcurrentCalls: 2,
		Now:                nextNow,
	})
	defer h.Close()

	initSession := func() (*httptest.ResponseRecorder, string) {
		rec := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`)
		return rec, rec.Header().Get(HeaderSessionID)
	}

	_, sidA := initSession()
	_, sidB := initSession()

	// Start an active tool call on sidA (oldest session); sidB stays idle.
	callADone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		callADone <- postMCP(t, h, sidA, `{"jsonrpc":"2.0","id":"req-a","method":"tools/call","params":{"name":"info_hold","arguments":{}}}`)
	}()
	var jobA string
	select {
	case jobA = <-workerStarted:
	case response := <-callADone:
		t.Fatalf("call A returned before worker start: %s", response.Body.String())
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for worker A start")
	}

	// Duplicate in-flight request ID on sidA must be rejected with -32600.
	dupRec := postMCP(t, h, sidA, `{"jsonrpc":"2.0","id":"req-a","method":"tools/call","params":{"name":"list_jobs","arguments":{}}}`)
	var dupResp RPCResponse
	_ = json.Unmarshal(dupRec.Body.Bytes(), &dupResp)
	if dupResp.Error == nil || dupResp.Error.Code != CodeInvalidRequest {
		t.Fatalf("expected -32600 duplicate request id, got %s", dupRec.Body.String())
	}

	// Creating sidC at MaxSessions=2 must evict idle sidB, NOT active sidA.
	_, sidC := initSession()
	if sidC == "" {
		t.Fatal("expected sidC to be created by evicting idle sidB")
	}
	if pingB := postMCP(t, h, sidB, `{"jsonrpc":"2.0","id":2,"method":"ping"}`); pingB.Code != http.StatusNotFound {
		t.Fatalf("expected evicted sidB to return 404, got %d", pingB.Code)
	}
	if pingA := postMCP(t, h, sidA, `{"jsonrpc":"2.0","id":2,"method":"ping"}`); pingA.Code != http.StatusOK {
		t.Fatalf("expected active sidA to survive eviction, got %d", pingA.Code)
	}

	// Start an active tool call on sidC as well; now all MaxSessions=2 sessions are busy.
	callCDone := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		callCDone <- postMCP(t, h, sidC, `{"jsonrpc":"2.0","id":"req-c","method":"tools/call","params":{"name":"info_hold","arguments":{}}}`)
	}()
	var jobC string
	select {
	case jobC = <-workerStarted:
	case response := <-callCDone:
		t.Fatalf("call C returned before worker start: %s", response.Body.String())
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for worker C start")
	}

	// Initializing sidD while both sessions have active calls must fail with -32000.
	recD, sidD := initSession()
	var respD RPCResponse
	_ = json.Unmarshal(recD.Body.Bytes(), &respD)
	if sidD != "" || respD.Error == nil || respD.Error.Code != CodeServerBusy {
		t.Fatalf("expected -32000 when all sessions busy, got sid=%q body=%s", sidD, recD.Body.String())
	}

	// Race DELETE /mcp on sidA with a concurrent ping on sidA; DELETE must cancel jobA.
	startDel := make(chan struct{})
	var delCode int
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		<-startDel
		delReq := httptest.NewRequest(http.MethodDelete, "/mcp", nil)
		delReq.Header.Set(HeaderSessionID, sidA)
		delRec := httptest.NewRecorder()
		h.HandleHTTP(delRec, delReq)
		delCode = delRec.Code
	}()
	go func() {
		defer wg.Done()
		<-startDel
		_ = postMCP(t, h, sidA, `{"jsonrpc":"2.0","id":3,"method":"ping"}`)
	}()
	close(startDel)
	wg.Wait()

	if delCode != http.StatusNoContent {
		t.Fatalf("DELETE sidA status=%d, want 204", delCode)
	}
	if gotJob := <-workerCancelled; gotJob != jobA {
		t.Fatalf("expected jobA (%s) cancelled by DELETE, got %s", jobA, gotJob)
	}
	<-callADone

	// Handler.Close() must cancel remaining active call on sidC and leave activeCount == 0.
	h.Close()
	if gotJob := <-workerCancelled; gotJob != jobC {
		t.Fatalf("expected jobC (%s) cancelled by Close, got %s", jobC, gotJob)
	}
	<-callCDone

	h.mu.Lock()
	leftActive := h.activeCount
	leftSessions := len(h.sessions)
	h.mu.Unlock()
	if leftActive != 0 || leftSessions != 0 {
		t.Fatalf("expected clean state after Close, got activeCount=%d sessions=%d", leftActive, leftSessions)
	}
}

// TestInterleavingMCPSSEProgressCancelBeforeAndAfterSetJobID deterministically tests
// three MCP cancellation schedules with zero sleeps: notifications/cancelled arriving
// before setJobID (late-cancel handoff), notifications/cancelled mid-SSE progress stream,
// and HTTP client disconnect mid-SSE stream (#2294).
func TestInterleavingMCPSSEProgressCancelBeforeAndAfterSetJobID(t *testing.T) {
	t.Run("cancel-before-setJobID", func(t *testing.T) {
		inPrepare := make(chan struct{})
		releasePrepare := make(chan struct{})
		workerStarted := make(chan struct{}, 1)
		workerCancelled := make(chan struct{}, 1)

		spawner := &mcpFakeSpawner{
			handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newMCPFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
					workerStarted <- struct{}{}
					cancelCh := make(chan struct{})
					go func() {
						_, _ = io.Copy(io.Discard, stdin)
						close(cancelCh)
					}()
					select {
					case <-cancelCh:
						workerCancelled <- struct{}{}
						fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
						return 130
					case <-termCh:
						workerCancelled <- struct{}{}
						return 137
					}
				})
			},
		}
		mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir(), Allowed: []string{}, Spawner: spawner}))
		if err != nil {
			t.Fatal(err)
		}
		defer mgr.Close(context.Background())

		pf := &fakePreflight{
			ops: []jobs.OperationSpec{{Op: "info/late", ToolName: "info_late", Kind: jobs.KindQuery}},
			prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
				close(inPrepare)
				<-releasePrepare
				// Intentionally return a prepared submission even though ctx was cancelled
				// to force mgr.Submit -> call.setJobID to exercise the late-cancel path.
				return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
			},
		}
		h := NewHandler(Config{Manager: mgr, Preflight: pf})
		defer h.Close()

		// Prove call.setJobID itself cancels the late-submitted job BEFORE waitForJobCompletion's
		// ctx.Done() fallback can run.
		var (
			setJobIDObserved      bool
			cancelledBeforeWait   bool
			observedStatusBeforeW jobs.Status
		)
		h.onAfterSetJobID = func(jobID string) {
			setJobIDObserved = true
			if snap, gerr := mgr.Get(jobID); gerr == nil && snap != nil {
				observedStatusBeforeW = snap.Status()
				rec := snap.Record()
				if snap.Status() == jobs.StatusCancelled || (rec.CancelRequested != nil && *rec.CancelRequested != "") {
					cancelledBeforeWait = true
				}
			}
		}

		sid := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`).Header().Get(HeaderSessionID)

		callDone := make(chan *httptest.ResponseRecorder, 1)
		go func() {
			callDone <- postMCP(t, h, sid, `{"jsonrpc":"2.0","id":42,"method":"tools/call","params":{"name":"info_late","arguments":{}}}`)
		}()
		<-inPrepare

		// Send notifications/cancelled BEFORE mgr.Submit / setJobID runs.
		cRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":42}}`)
		if cRec.Code != http.StatusAccepted {
			t.Fatalf("notifications/cancelled status=%d", cRec.Code)
		}
		close(releasePrepare)

		<-callDone
		if !setJobIDObserved || !cancelledBeforeWait {
			t.Fatalf("expected call.setJobID to cancel job before waitForJobCompletion: observed=%v cancelled=%v status=%s", setJobIDObserved, cancelledBeforeWait, observedStatusBeforeW)
		}
		summaries := mgr.Summaries("")
		if len(summaries) != 1 {
			t.Fatalf("expected 1 submitted job, got %d", len(summaries))
		}
		finalSnap, werr := mgr.Wait(context.Background(), summaries[0].ID, 3*time.Second)
		if werr != nil || finalSnap.Status() != jobs.StatusCancelled {
			t.Fatalf("expected late-submitted job to reach cancelled status, got snap=%v err=%v", finalSnap, werr)
		}
		select {
		case <-workerStarted:
			// If the worker spawned before Cancel took effect, it must have received cancellation.
			select {
			case <-workerCancelled:
			case <-time.After(3 * time.Second):
				t.Fatal("spawned worker was not cancelled")
			}
		default:
		}
	})

	for _, mode := range []string{"cancel-mid-sse", "disconnect-mid-sse"} {
		t.Run(mode, func(t *testing.T) {
			workerCancelled := make(chan struct{}, 1)
			spawner := &mcpFakeSpawner{
				handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
					return newMCPFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
						fmt.Fprintln(stdout, `{"event":"progress","stage":"scan","message":"halfway"}`)
						cancelCh := make(chan struct{})
						go func() {
							_, _ = io.Copy(io.Discard, stdin)
							close(cancelCh)
						}()
						select {
						case <-cancelCh:
							workerCancelled <- struct{}{}
							fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
							return 130
						case <-termCh:
							workerCancelled <- struct{}{}
							return 137
						}
					})
				},
			}
			mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir(), Allowed: []string{}, Spawner: spawner}))
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Close(context.Background())

			pf := &fakePreflight{
				ops: []jobs.OperationSpec{{Op: "info/sse", ToolName: "info_sse", Kind: jobs.KindQuery}},
				prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
					return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
				},
			}
			h := NewHandler(Config{Manager: mgr, Preflight: pf})
			defer h.Close()

			sid := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`).Header().Get(HeaderSessionID)

			progressSeen := make(chan struct{})
			var seenOnce sync.Once
			sw := newSyncSSEWriter(func() {
				seenOnce.Do(func() { close(progressSeen) })
			})

			reqCtx, reqCancel := context.WithCancel(context.Background())
			defer reqCancel()
			body := `{"jsonrpc":"2.0","id":77,"method":"tools/call","params":{"name":"info_sse","arguments":{},"_meta":{"progressToken":"tok-77"}}}`
			req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(body)).WithContext(reqCtx)
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("Accept", "text/event-stream")
			req.Header.Set(HeaderSessionID, sid)

			callDone := make(chan struct{})
			go func() {
				defer close(callDone)
				h.HandleHTTP(sw, req)
			}()

			select {
			case <-progressSeen:
			case <-time.After(3 * time.Second):
				t.Fatal("timed out waiting for SSE progress frame")
			}

			if mode == "cancel-mid-sse" {
				cRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":77}}`)
				if cRec.Code != http.StatusAccepted {
					t.Fatalf("notifications/cancelled status=%d", cRec.Code)
				}
			} else {
				reqCancel()
			}

			<-callDone
			select {
			case <-workerCancelled:
			case <-time.After(3 * time.Second):
				t.Fatalf("%s: underlying job worker was not cancelled", mode)
			}

			code, ct, out := sw.snapshot()
			if code != http.StatusOK || !strings.HasPrefix(ct, "text/event-stream") {
				t.Fatalf("%s: unexpected SSE response code=%d ct=%q", mode, code, ct)
			}
			if !strings.Contains(out, `"progressToken":"tok-77"`) || !strings.Contains(out, `"id":77`) {
				t.Fatalf("%s: expected progress + final JSON-RPC SSE frames, got:\n%s", mode, out)
			}
			h.mu.Lock()
			active := h.activeCount
			h.mu.Unlock()
			if active != 0 {
				t.Fatalf("%s: leaked activeCount=%d", mode, active)
			}
		})
	}
}

func TestMCPBranchesWaitOnPreparedSubmissionKind(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	jobRelease := make(chan struct{})
	defer close(jobRelease)

	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				if online, _ := req.Params["online"].(bool); !online {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"details":{}}}`)
					return 0
				}
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				select {
				case <-jobRelease:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				case <-cancelCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130}}`)
					return 130
				case <-termCh:
					return 137
				}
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

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{
			{
				Op:            "data/recheck",
				ToolName:      "data_recheck",
				Kind:          jobs.KindQuery,
				Summary:       "Compare recorded resource releases",
				Certification: "experimental",
			},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			if online, _ := req.Params["online"].(bool); online {
				return &jobs.PreparedSubmission{
					Op:     req.Op,
					Kind:   jobs.KindJob,
					Params: req.Params,
				}, nil
			}
			return &jobs.PreparedSubmission{
				Op:     req.Op,
				Kind:   jobs.KindQuery,
				Params: req.Params,
			}, nil
		},
	}

	h := NewHandler(Config{
		Manager:   mgr,
		Preflight: pf,
		AllowJobs: true,
	})
	defer h.Close()

	initRec := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`)
	sid := initRec.Header().Get(HeaderSessionID)

	// 1. An offline check (sub.Kind == KindQuery) waits for completion and returns status="succeeded".
	listRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"data_recheck","arguments":{}}}`)
	var listResp struct {
		Result struct {
			IsError           bool           `json:"isError"`
			StructuredContent map[string]any `json:"structuredContent"`
		} `json:"result"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &listResp); err != nil {
		t.Fatalf("unmarshal list response: %v", err)
	}
	if listResp.Result.IsError || listResp.Result.StructuredContent["status"] != "succeeded" {
		t.Fatalf("expected the offline call to wait until succeeded, got %s", listRec.Body.String())
	}

	// 2. An online check (sub.Kind == KindJob despite catalog KindQuery) returns immediately without blocking.
	done := make(chan string, 1)
	go func() {
		dlRec := postMCP(t, h, sid, `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"data_recheck","arguments":{"online":true}}}`)
		done <- dlRec.Body.String()
	}()
	select {
	case body := <-done:
		var dlResp struct {
			Result struct {
				IsError           bool           `json:"isError"`
				StructuredContent map[string]any `json:"structuredContent"`
			} `json:"result"`
		}
		if err := json.Unmarshal([]byte(body), &dlResp); err != nil {
			t.Fatalf("unmarshal download response: %v", err)
		}
		if dlResp.Result.IsError {
			t.Fatalf("expected download call isError=false, got %s", body)
		}
		jobID, _ := dlResp.Result.StructuredContent["id"].(string)
		if jobID == "" {
			t.Fatalf("expected nonempty job id for async download call, got %s", body)
		}
		status, _ := dlResp.Result.StructuredContent["status"].(string)
		if status != "queued" && status != "running" {
			t.Fatalf("expected async download call status in (queued, running) while worker is blocked, got %q (%s)", status, body)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("MCP download call blocked waiting on sub.Kind=job because catalog Kind was query")
	}
}

func TestM28SessionTouchMonotonic(t *testing.T) {
	newer := time.Unix(100, 0)
	h := &Handler{cfg: Config{SessionTTL: time.Hour}, now: func() time.Time { return newer.Add(-time.Second) }, sessions: map[string]*session{"s": {lastSeen: newer}}}
	if _, ok := h.touchSession("s"); !ok {
		t.Fatal("session lost")
	}
	if h.sessions["s"].lastSeen.Before(newer) {
		t.Fatal("lastSeen moved backward")
	}
}

func TestM28AcceptEventStream(t *testing.T) {
	for _, tc := range []struct {
		header string
		want   bool
	}{
		{"application/json, text/event-stream;q=0", false},
		{"*/*;q=1, text/event-stream;q=0", false},
		{"text/*;q=0.5", true},
		{"text/event-stream;q=0.5, */*;q=0", true},
		{"application/x-text/event-stream", false},
		{"text/event-stream;q=oops", false},
	} {
		if got := acceptsEventStream(tc.header); got != tc.want {
			t.Errorf("%q: got %v want %v", tc.header, got, tc.want)
		}
	}
}

func TestM28ReportSelectionIgnoresDirectories(t *testing.T) {
	dir := t.TempDir()
	file := filepath.Join(dir, "a"+reportFileSuffix)
	if err := os.WriteFile(file, []byte("report"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(filepath.Join(dir, "z"+reportFileSuffix), 0700); err != nil {
		t.Fatal(err)
	}
	got, err := selectReportFileInDir(dir)
	if err != nil || got != file {
		t.Fatalf("selected %q, %v; want %q", got, err, file)
	}
}

func TestM28ReportCandidateUsesConfinedClassification(t *testing.T) {
	for _, tc := range []struct {
		name string
		meta confined.FileMeta
		want bool
	}{
		{"regular", confined.FileMeta{IsRegular: true}, true},
		{"OneDrive placeholder", confined.FileMeta{Mode: os.ModeIrregular, IsRegular: true, IsOnlineOnly: true, IsCloudPlaceholder: true}, true},
		{"junction", confined.FileMeta{Mode: os.ModeIrregular, IsJunction: true, IsSymlink: true}, false},
		{"symlink", confined.FileMeta{Mode: os.ModeSymlink, IsSymlink: true}, false},
		{"directory", confined.FileMeta{Mode: os.ModeDir, IsDir: true}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.meta.MtimeNs = 1700000000123456789
			mtime, got := reportCandidateMtime(tc.meta)
			if got != tc.want {
				t.Errorf("selectable=%v want %v", got, tc.want)
			}
			if mtime != float64(1700000000)+float64(123456789)*1e-9 {
				t.Errorf("mtime=%v", mtime)
			}
		})
	}
}
