package server

import (
	"context"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestNativeSourceJobsInfoChipDetailedNotHiddenByNonDetailed(t *testing.T) {
	t.Parallel()

	base := realServerTempDir(t)
	allowedDir := filepath.Join(base, "allowed")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	writeTracked := func(name string, data []byte) (string, map[string]any) {
		t.Helper()
		p := filepath.Join(allowedDir, name)
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
		past := time.Now().Add(-10 * time.Second).Truncate(time.Millisecond)
		if err := os.Chtimes(p, past, past); err != nil {
			t.Fatal(err)
		}
		st, err := os.Stat(p)
		if err != nil {
			t.Fatal(err)
		}
		return p, map[string]any{
			"path":           p,
			"canonical_path": p,
			"fingerprint":    testWGSEFP1(t, data),
			"exists":         true,
			"size_bytes":     st.Size(),
			"mtime":          st.ModTime().UTC().Format(time.RFC3339Nano),
		}
	}

	rawData := []byte("# 23andMe raw data\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1000\tAA\n")
	rawPath, rawRec := writeTracked("genome.txt", rawData)
	_, rawHTMLRec := writeTracked("genome_raw_info.html", []byte("<html>Microarray RAW File Summary</html>"))
	rawHTMLRec["role"] = "raw_info_html"
	_, listHTMLRec := writeTracked("known_chips.html", []byte("<html>Known microarray chips</html>"))
	listHTMLRec["role"] = "chip_list_html"

	resultsByTag := map[string]map[string]any{
		"detailed": {
			"schema": "wgsextract.result/1", "command": "microarray identify", "status": "ok", "exit_code": 0,
			"inputs":  []any{rawRec},
			"outputs": []any{rawHTMLRec},
			"metrics": map[string]any{"probes": 1, "nocalls": 0, "build": "GRCh37"},
			"details": map[string]any{"totals": map[string]any{"num_probes": 1, "nocalls": 0}},
		},
		"quick": {
			"schema": "wgsextract.result/1", "command": "microarray identify", "status": "ok", "exit_code": 0,
			"inputs":  []any{rawRec},
			"outputs": []any{},
			"metrics": map[string]any{"markers": 1, "revision": "23andme_v5"},
		},
		"list_only": {
			"schema": "wgsextract.result/1", "command": "microarray identify", "status": "ok", "exit_code": 0,
			"inputs":  []any{rawRec},
			"outputs": []any{listHTMLRec},
			"metrics": map[string]any{"revisions": 82},
		},
		"detailed_no_html": {
			"schema": "wgsextract.result/1", "command": "microarray identify", "status": "ok", "exit_code": 0,
			"inputs":  []any{rawRec},
			"outputs": []any{},
			"metrics": map[string]any{"probes": 1, "nocalls": 0, "build": "GRCh37"},
			"details": map[string]any{"totals": map[string]any{"num_probes": 1, "nocalls": 0}},
		},
	}

	var clockMu sync.Mutex
	curTime := time.Now().UTC().Truncate(time.Second)
	setClock := func(tVal time.Time) {
		clockMu.Lock()
		curTime = tVal
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			tag, _ := spec.Request.Params["_tag"].(string)
			return resultsByTag[tag]
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: filepath.Join(base, "jobs"),
		Allowed: []string{allowedDir},
		MaxJobs: 2,
		Now:     nowFn,
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr,
		PreflightAllowed: []string{allowedDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)
	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	querySource := func(src string) []map[string]any {
		t.Helper()
		resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source="+url.QueryEscape(src), nil, headers)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/jobs?source=%s failed: status=%d body=%v", src, resp.StatusCode, body)
		}
		rawJobs, _ := body["jobs"].([]any)
		out := make([]map[string]any, 0, len(rawJobs))
		for _, item := range rawJobs {
			if m, ok := item.(map[string]any); ok {
				out = append(out, m)
			}
		}
		return out
	}

	// 1. Earlier detailed microarray/identify run succeeds.
	t0 := time.Now().UTC().Truncate(time.Second)
	setClock(t0)
	detailedJob, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "microarray/identify",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": rawPath, "detailed": true, "_tag": "detailed"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), detailedJob.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// 2. Newer non-detailed quick detection run on the same file succeeds.
	setClock(t0.Add(10 * time.Second))
	quickJob, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "microarray/identify",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": rawPath, "detailed": false, "_tag": "quick"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), quickJob.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// 3. Even newer list_revisions-only run with the same tracked input and a valid
	// known_chips.html output succeeds; only the detailed filter excludes it.
	setClock(t0.Add(20 * time.Second))
	listJob, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "microarray/identify",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": rawPath, "list_revisions": true, "detailed": false, "_tag": "list_only"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), listJob.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// Source lookup MUST skip non-detailed runs before deduplication and return the detailed job.
	got := querySource(rawPath)
	if len(got) != 1 || got[0]["id"] != detailedJob.ID() {
		t.Fatalf("expected earlier detailed microarray/identify job %s to survive newer non-detailed runs, got %v", detailedJob.ID(), got)
	}

	// 4. Newer --detailed --no-html run (no HTML outputs) is returned cleanly once its input verifies.
	setClock(t0.Add(30 * time.Second))
	detailedNoHTMLJob, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "microarray/identify",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": rawPath, "detailed": true, "html": false, "_tag": "detailed_no_html"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), detailedNoHTMLJob.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}
	gotNoHTML := querySource(rawPath)
	if len(gotNoHTML) != 1 || gotNoHTML[0]["id"] != detailedNoHTMLJob.ID() {
		t.Fatalf("expected detailed --no-html microarray/identify job %s to be returned, got %v", detailedNoHTMLJob.ID(), gotNoHTML)
	}

	// 5. Replacing the file on disk invalidates the fingerprint so stale stats are NOT returned.
	if err := os.WriteFile(rawPath, []byte("# replaced content\nrs9\t1\t9999\tGG\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if after := querySource(rawPath); len(after) != 0 {
		t.Fatalf("expected replaced file to invalidate saved microarray/identify result, got %v", after)
	}
}
