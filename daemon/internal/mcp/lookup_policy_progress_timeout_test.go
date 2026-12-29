package mcp

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

// P1-2: Read-only MCP lookups refuse cloud placeholders before opening or reading them,
// including report_section when given a directory containing multiple *_personal_report.json files.
func TestMCPLookupsRefuseCloudPlaceholdersWithoutOpening(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	manifestFile := filepath.Join(allowedDir, "sample.manifest.json")
	variantsFile := filepath.Join(allowedDir, "sample_variants.sqlite")
	reportDir := filepath.Join(allowedDir, "reports")
	if err := os.MkdirAll(reportDir, 0o755); err != nil {
		t.Fatal(err)
	}
	olderReport := filepath.Join(reportDir, "a_personal_report.json")
	newerReport := filepath.Join(reportDir, "b_personal_report.json")
	for _, p := range []string{manifestFile, variantsFile, olderReport, newerReport} {
		if err := os.WriteFile(p, []byte("{}"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// Make newerReport strictly newer than olderReport.
	oldTime := time.Now().Add(-10 * time.Minute)
	newTime := time.Now().Add(-1 * time.Minute)
	_ = os.Chtimes(olderReport, oldTime, oldTime)
	_ = os.Chtimes(newerReport, newTime, newTime)

	onlineSet := map[string]bool{
		manifestFile: true,
		variantsFile: true,
		newerReport:  true,
	}
	var lookupCalls atomic.Int32
	pf := &countingLookupPreflight{
		onRun: func() { lookupCalls.Add(1) },
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:       t.TempDir(),
		Allowed:        []string{allowedDir},
		DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	handler := NewHandler(Config{
		Manager:   mgr,
		Preflight: pf,
		AllowJobs: false,
		OnlineOnlyCheck: func(_ context.Context, path string) (bool, error) {
			return onlineSet[filepath.Clean(path)], nil
		},
	})
	defer handler.Close()

	initRec := postMCP(t, handler, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
	sid := initRec.Header().Get(HeaderSessionID)

	cases := []struct {
		name         string
		pathArg      string
		expectedFile string
	}{
		{"read_manifest", manifestFile, "sample.manifest.json"},
		{"query_variants", variantsFile, "sample_variants.sqlite"},
		{"report_section", reportDir, "b_personal_report.json"},
	}

	for i, tc := range cases {
		rec := postMCP(t, handler, sid, fmt.Sprintf(
			`{"jsonrpc":"2.0","id":%d,"method":"tools/call","params":{"name":%q,"arguments":{"path":%q}}}`,
			i+10, tc.name, tc.pathArg,
		))
		if rec.Code != http.StatusOK {
			t.Fatalf("%s status = %d: %s", tc.name, rec.Code, rec.Body.String())
		}
		var env struct {
			Result CallToolResult `json:"result"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatalf("%s unmarshal: %v", tc.name, err)
		}
		if !env.Result.IsError {
			t.Fatalf("%s expected isError=true refusal for online-only placeholder, got: %s", tc.name, rec.Body.String())
		}
		if !strings.Contains(rec.Body.String(), `"file_online_only"`) || !strings.Contains(rec.Body.String(), tc.expectedFile) {
			t.Fatalf("%s expected file_online_only naming %q, got: %s", tc.name, tc.expectedFile, rec.Body.String())
		}
	}

	if got := lookupCalls.Load(); got != 0 {
		t.Fatalf("SECURITY REGRESSION: RunLookup was invoked %d times despite online-only placeholders", got)
	}
}

type countingLookupPreflight struct {
	onRun func()
}

func (c *countingLookupPreflight) ListOperations(context.Context, jobs.PreflightContext) ([]jobs.OperationSpec, error) {
	return nil, nil
}
func (c *countingLookupPreflight) DescribeOperation(context.Context, string, jobs.PreflightContext) (*jobs.OperationDescription, error) {
	return nil, nil
}
func (c *countingLookupPreflight) Estimate(context.Context, jobs.EstimateRequest) (*jobs.Estimate, error) {
	return nil, nil
}
func (c *countingLookupPreflight) PrepareSubmission(context.Context, jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
	return nil, nil
}
func (c *countingLookupPreflight) ListLookups(context.Context, jobs.PreflightContext) ([]jobs.LookupSpec, error) {
	return []jobs.LookupSpec{
		{Name: "read_manifest", Route: "manifest", Summary: "Read manifest"},
		{Name: "query_variants", Route: "variants", Summary: "Query variants"},
		{Name: "report_section", Route: "report", Summary: "Read report"},
	}, nil
}
func (c *countingLookupPreflight) RunLookup(_ context.Context, name string, args map[string]any, _ jobs.PreflightContext) (jobs.LookupResult, error) {
	if c.onRun != nil {
		c.onRun()
	}
	return jobs.LookupDocument{"lookup": name, "args": args}, nil
}

// P1-3 + P1-4 + P2-1b: Verify read-only MCP forces card=false even when manager has Card=true,
// hides guarded removal/receipt ops even when AllowDestructive=true, and streams notifications/progress
// when a query call includes _meta.progressToken.
func TestMCPReadOnlyForcesCardFalseHidesGuardedOpsAndStreamsProgress(t *testing.T) {
	t.Parallel()
	allowedDir := t.TempDir()
	inFile := filepath.Join(allowedDir, "sample.bam")
	if err := os.WriteFile(inFile, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}

	var (
		mu          sync.Mutex
		gotRequests []jobs.WorkerRequest
	)
	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				mu.Lock()
				gotRequests = append(gotRequests, req)
				mu.Unlock()
				fmt.Fprintln(stdout, `{"event":"progress","stage":"scan","step":"info","message":"reading header","fraction":0.25}`)
				time.Sleep(15 * time.Millisecond)
				fmt.Fprintln(stdout, `{"event":"progress","stage":"scan","step":"info","message":"computing depth","fraction":0.75}`)
				time.Sleep(15 * time.Millisecond)
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"metrics":{"depth":31.5}}}`)
				return 0
			})
		},
	}

	cardTrue := true
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:       t.TempDir(),
		Allowed:        []string{allowedDir},
		Card:           &cardTrue,
		Spawner:        spawner,
		DesktopDataDir: filepath.Join(t.TempDir(), "no-gui"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{
			{Op: "qc/coverage", ToolName: "qc_coverage", Kind: jobs.KindQuery, Summary: "Quick coverage", Certification: "tested"},
			{Op: jobs.VerifyConversionOp, ToolName: "bam_verify_conversion", Kind: jobs.KindJob, Summary: "Verify", Certification: "tested"},
			{Op: jobs.RemoveSourceOp, ToolName: "bam_remove_source", Kind: jobs.KindJob, Summary: "Remove", Certification: "tested", Destructive: true, Deletes: true},
			{Op: jobs.ReferenceRemovalOp, ToolName: "ref_remove", Kind: jobs.KindJob, Summary: "Ref delete", Certification: "tested", Destructive: true, Deletes: true},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			return &jobs.PreparedSubmission{Op: req.Op, Kind: jobs.KindQuery, Params: req.Params}, nil
		},
	}

	// 1. Even with AllowJobs=true and AllowDestructive=true, guarded ops stay hidden from tools/list.
	rwHandler := NewHandler(Config{
		Manager:          mgr,
		Preflight:        pf,
		AllowJobs:        true,
		AllowDestructive: true,
	})
	defer rwHandler.Close()
	rwInit := postMCP(t, rwHandler, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
	rwSID := rwInit.Header().Get(HeaderSessionID)
	rwList := postMCP(t, rwHandler, rwSID, `{"jsonrpc":"2.0","id":2,"method":"tools/list"}`)
	for _, forbidden := range []string{"bam_verify_conversion", "bam_remove_source", "ref_remove"} {
		if strings.Contains(rwList.Body.String(), forbidden) {
			t.Fatalf("guarded op %q must not be offered in tools/list: %s", forbidden, rwList.Body.String())
		}
	}

	// 2. Read-only handler: forces Card=false AND streams notifications/progress when progressToken is set!
	roHandler := NewHandler(Config{
		Manager:   mgr,
		Preflight: pf,
		AllowJobs: false,
	})
	defer roHandler.Close()

	initRec := postMCP(t, roHandler, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}`)
	sid := initRec.Header().Get(HeaderSessionID)

	req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(fmt.Sprintf(
		`{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"qc_coverage","arguments":{"input":%q},"_meta":{"progressToken":"tok-42"}}}`,
		inFile,
	)))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	req.Header.Set(HeaderSessionID, sid)
	rec := httptest.NewRecorder()
	roHandler.HandleHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("progress query status = %d: %s", rec.Code, rec.Body.String())
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "text/event-stream") {
		t.Fatalf("expected text/event-stream for progressToken query, got %q (body=%s)", ct, rec.Body.String())
	}

	// Parse SSE frames: expect notifications/progress frames with progressToken="tok-42" and final JSON-RPC response id=9.
	var (
		progressCount int
		sawHeaderMsg  bool
		sawDepthMsg   bool
		sawFinalResp  bool
	)
	scanner := bufio.NewScanner(strings.NewReader(rec.Body.String()))
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.HasPrefix(line, "data: ") {
			continue
		}
		payload := strings.TrimPrefix(line, "data: ")
		var msg map[string]any
		if err := json.Unmarshal([]byte(payload), &msg); err != nil {
			t.Fatalf("invalid SSE JSON frame %q: %v", payload, err)
		}
		if msg["method"] == "notifications/progress" {
			progressCount++
			params, _ := msg["params"].(map[string]any)
			if params["progressToken"] != "tok-42" {
				t.Fatalf("wrong progressToken in %s", payload)
			}
			mStr, _ := params["message"].(string)
			if strings.Contains(mStr, "reading header") {
				sawHeaderMsg = true
			}
			if strings.Contains(mStr, "computing depth") {
				sawDepthMsg = true
			}
		} else if _, hasResult := msg["result"]; hasResult {
			sawFinalResp = true
			if !strings.Contains(payload, `"depth":31.5`) || !strings.Contains(payload, `"isError":false`) {
				t.Fatalf("unexpected final SSE result frame: %s", payload)
			}
		}
	}
	if progressCount == 0 || !sawHeaderMsg || !sawDepthMsg || !sawFinalResp {
		t.Fatalf("missing expected progress/result SSE frames (count=%d header=%v depth=%v final=%v):\n%s",
			progressCount, sawHeaderMsg, sawDepthMsg, sawFinalResp, rec.Body.String())
	}

	// Verify Card was forced to false in WorkerRequest despite manager Card=true!
	mu.Lock()
	defer mu.Unlock()
	if len(gotRequests) != 1 {
		t.Fatalf("expected 1 worker request, got %d", len(gotRequests))
	}
	if gotRequests[0].Card == nil || *gotRequests[0].Card != false {
		t.Fatalf("SECURITY REGRESSION: read-only MCP query must force Card=false, got %v", gotRequests[0].Card)
	}
}

// P1-6: Verify stalled/incomplete MCP POST body reads time out cleanly via InputTimeout.
func TestMCPBodyReadTimeoutClosesSlowIncompleteRequest(t *testing.T) {
	t.Parallel()
	handler := NewHandler(Config{
		InputTimeout: 120 * time.Millisecond,
	})
	defer handler.Close()

	ts := httptest.NewServer(http.HandlerFunc(handler.HandleHTTP))
	defer ts.Close()

	addr := strings.TrimPrefix(ts.URL, "http://")
	conn, err := net.DialTimeout("tcp", addr, 2*time.Second)
	if err != nil {
		t.Fatalf("dial %s: %v", addr, err)
	}
	defer conn.Close()

	// Send valid POST headers declaring Content-Length: 100 but only send 10 bytes and stall.
	partial := "POST /mcp HTTP/1.1\r\n" +
		"Host: " + addr + "\r\n" +
		"Content-Type: application/json\r\n" +
		"Content-Length: 100\r\n\r\n" +
		`{"jsonrpc"`
	if _, err := io.WriteString(conn, partial); err != nil {
		t.Fatalf("write partial request: %v", err)
	}

	_ = conn.SetReadDeadline(time.Now().Add(2 * time.Second))
	resp, err := http.ReadResponse(bufio.NewReader(conn), nil)
	if err != nil {
		t.Fatalf("read 408 response: %v", err)
	}
	bodyBytes, err := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	_ = conn.Close()
	if err != nil {
		t.Fatalf("read 408 body: %v", err)
	}
	if resp.StatusCode != http.StatusRequestTimeout || !resp.Close || !strings.Contains(string(bodyBytes), `"timeout"`) {
		t.Fatalf("expected 408 Request Timeout with Connection: close for stalled MCP body read, got status=%d close=%v body=%q", resp.StatusCode, resp.Close, string(bodyBytes))
	}
}
