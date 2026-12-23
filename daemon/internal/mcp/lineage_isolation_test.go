package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestMCPLineageMtTwoCallsIsolateDefaultOutdirWithMatchingJobIDs(t *testing.T) {
	allowedDir := t.TempDir()
	byron := filepath.Join(allowedDir, "byron.vcf.gz")
	ladan := filepath.Join(allowedDir, "ladan.vcf.gz")
	outRoot := filepath.Join(allowedDir, "output")
	for _, p := range []string{byron, ladan} {
		if err := os.WriteFile(p, []byte("vcf"), 0o600); err != nil {
			t.Fatalf("write %s: %v", p, err)
		}
	}
	if err := os.MkdirAll(outRoot, 0o755); err != nil {
		t.Fatalf("mkdir outRoot: %v", err)
	}

	var (
		mu             sync.Mutex
		preparedJobIDs []string
		workerOutdirs  []string
		writtenReports []string
	)

	spawner := &mcpFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newMCPFakeWorker(func(req jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				outdir, _ := req.Params["outdir"].(string)
				if err := os.MkdirAll(outdir, 0o755); err != nil {
					return 1
				}
				report := filepath.Join(outdir, "haplogrep_results.txt")
				inputPath, _ := req.Params["input"].(string)
				if err := os.WriteFile(report, []byte("source="+filepath.Base(inputPath)+"\n"), 0o600); err != nil {
					return 1
				}
				mu.Lock()
				workerOutdirs = append(workerOutdirs, outdir)
				writtenReports = append(writtenReports, report)
				mu.Unlock()
				payload, _ := json.Marshal(map[string]any{
					"event": "result",
					"result": map[string]any{
						"status":    "ok",
						"exit_code": 0,
						"outputs":   []map[string]any{{"path": report, "role": "haplogroup_report"}},
					},
				})
				fmt.Fprintln(stdout, string(payload))
				return 0
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:      t.TempDir(),
		Allowed:       []string{allowedDir},
		DefaultOutdir: outRoot,
		Spawner:       spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	pf := &fakePreflight{
		ops: []jobs.OperationSpec{
			{
				Op:          "lineage/mt",
				ToolName:    "lineage_mt",
				Kind:        jobs.KindJob,
				InputSchema: map[string]any{"type": "object"},
			},
		},
		prepare: func(_ context.Context, req jobs.PrepareRequest) (*jobs.PreparedSubmission, error) {
			if err := jobs.RequireUUIDv4(req.JobID); err != nil {
				return nil, fmt.Errorf("expected pre-generated UUIDv4 in MCP PrepareSubmission, got %q: %w", req.JobID, err)
			}
			mu.Lock()
			preparedJobIDs = append(preparedJobIDs, req.JobID)
			mu.Unlock()
			outdir, _ := req.Params["outdir"].(string)
			if outdir == "" {
				outdir = filepath.Join(outRoot, "ancestry-"+req.JobID)
			}
			params := map[string]any{}
			for k, v := range req.Params {
				params[k] = v
			}
			params["outdir"] = outdir
			return &jobs.PreparedSubmission{
				Op:           req.Op,
				Kind:         jobs.KindJob,
				Params:       params,
				Outdir:       outdir,
				WriteFolders: []string{outdir},
			}, nil
		},
	}

	h := NewHandler(Config{
		Manager:   mgr,
		Preflight: pf,
		AllowJobs: true,
		ContextProvider: func() jobs.PreflightContext {
			return jobs.PreflightContext{
				Allowed:       []string{allowedDir},
				DefaultOutdir: outRoot,
				Network:       "off",
			}
		},
	})

	initRec := postMCP(t, h, "", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}`)
	if initRec.Code != http.StatusOK {
		t.Fatalf("initialize failed: %d %s", initRec.Code, initRec.Body.String())
	}
	sessionID := initRec.Header().Get(HeaderSessionID)

	callLineageMt := func(rpcID int, inputPath string) string {
		t.Helper()
		body, _ := json.Marshal(map[string]any{
			"jsonrpc": "2.0",
			"id":      rpcID,
			"method":  "tools/call",
			"params": map[string]any{
				"name":      "lineage_mt",
				"arguments": map[string]any{"input": inputPath},
			},
		})
		rec := postMCP(t, h, sessionID, string(body))
		if rec.Code != http.StatusOK {
			t.Fatalf("tools/call failed: %d %s", rec.Code, rec.Body.String())
		}
		var env struct {
			Result struct {
				IsError           bool           `json:"isError"`
				StructuredContent map[string]any `json:"structuredContent"`
			} `json:"result"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &env); err != nil {
			t.Fatalf("unmarshal tools/call: %v (%s)", err, rec.Body.String())
		}
		if env.Result.IsError {
			t.Fatalf("tools/call returned error: %s", rec.Body.String())
		}
		id, _ := env.Result.StructuredContent["id"].(string)
		if id == "" {
			t.Fatalf("missing job id in tools/call result: %s", rec.Body.String())
		}
		snap, err := mgr.Wait(context.Background(), id, 5*1e9)
		if err != nil || snap == nil || snap.Status() != jobs.StatusSucceeded {
			t.Fatalf("job %s did not succeed: snap=%v err=%v", id, snap, err)
		}
		return id
	}

	id1 := callLineageMt(2, byron)
	id2 := callLineageMt(3, ladan)

	if id1 == id2 {
		t.Fatalf("expected distinct MCP job IDs, both were %q", id1)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(preparedJobIDs) != 2 || preparedJobIDs[0] != id1 || preparedJobIDs[1] != id2 {
		t.Fatalf("PrepareSubmission job IDs %v did not match submitted IDs [%s, %s]", preparedJobIDs, id1, id2)
	}
	if len(workerOutdirs) != 2 || workerOutdirs[0] == workerOutdirs[1] {
		t.Fatalf("expected two distinct isolated outdirs, got %v", workerOutdirs)
	}
	if workerOutdirs[0] != filepath.Join(outRoot, "ancestry-"+id1) || workerOutdirs[1] != filepath.Join(outRoot, "ancestry-"+id2) {
		t.Fatalf("unexpected outdirs: %v", workerOutdirs)
	}
	firstData, err := os.ReadFile(writtenReports[0])
	if err != nil || string(firstData) != "source=byron.vcf.gz\n" {
		t.Fatalf("first report altered or missing: %q err=%v", string(firstData), err)
	}
	secondData, err := os.ReadFile(writtenReports[1])
	if err != nil || string(secondData) != "source=ladan.vcf.gz\n" {
		t.Fatalf("second report altered or missing: %q err=%v", string(secondData), err)
	}
}
