package server

import (
	"context"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

func TestGuidedSourceLookupAndJobEndpointsSameSecondAndBackwardClock(t *testing.T) {
	t.Parallel()
	base := evalTestDir(t)
	allowedDir := filepath.Join(base, "genomes")
	if err := os.MkdirAll(allowedDir, 0o755); err != nil {
		t.Fatal(err)
	}

	writeTrackedFile := func(name string, data []byte) (string, map[string]any) {
		p := filepath.Join(allowedDir, name)
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
		past := time.Date(2026, 12, 16, 10, 0, 0, 0, time.UTC)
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

	vcfPath, vcfRec := writeTrackedFile("sample.vcf", []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\n"))
	vcfRec["kind"] = "vcf"
	_, out1 := writeTrackedFile("out1.json", []byte(`{"run":1}`))
	_, out2 := writeTrackedFile("out2.json", []byte(`{"run":2}`))
	_, out3 := writeTrackedFile("out3.json", []byte(`{"run":3}`))
	_, outSlow := writeTrackedFile("out-slow.json", []byte(`{"run":"slow"}`))
	_, outFast := writeTrackedFile("out-fast.json", []byte(`{"run":"fast"}`))

	var resMu sync.Mutex
	resultsByTag := map[string]map[string]any{
		"run1": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out1},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"run2": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out2},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"run3": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{out3},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"slow": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{outSlow},
			"metrics": map[string]any{"vcf_multisample": false},
		},
		"fast": {
			"schema": "wgsextract.result/1", "command": "lineage y", "status": "ok", "exit_code": 0,
			"inputs": []any{vcfRec}, "outputs": []any{outFast},
			"metrics": map[string]any{"vcf_multisample": false},
		},
	}

	slowStarted := make(chan struct{})
	releaseSlow := make(chan struct{})
	spawner := &staticResultSpawner{
		buildResult: func(spec jobs.WorkerLaunchSpec) map[string]any {
			tag, _ := spec.Request.Params["_tag"].(string)
			if tag == "slow" {
				close(slowStarted)
				<-releaseSlow
			}
			resMu.Lock()
			defer resMu.Unlock()
			return resultsByTag[tag]
		},
	}

	var clockMu sync.Mutex
	curTime := time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC)
	setClock := func(ts time.Time) {
		clockMu.Lock()
		curTime = ts
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	jobsDir := filepath.Join(base, "jobs")
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		MaxJobs: 4,
		Now:     nowFn,
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}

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

	fetchRaw := func(path string) string {
		t.Helper()
		req, err := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp, err := ts.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		b, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status=%d body=%s", path, resp.StatusCode, string(b))
		}
		return string(b)
	}

	assertNoInternalFields := func(path string) {
		t.Helper()
		raw := fetchRaw(path)
		for _, forbidden := range []string{"created_seq", "finished_seq", "created_ns", "started_ns", "finished_ns"} {
			if strings.Contains(raw, forbidden) {
				t.Fatalf("GET %s leaked internal field %q: %s", path, forbidden, raw)
			}
		}
	}

	querySource := func() []map[string]any {
		t.Helper()
		resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source="+url.QueryEscape(vcfPath), nil, headers)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET /v1/jobs?source failed: status=%d body=%v", resp.StatusCode, body)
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

	listJobIDs := func(path string) []string {
		t.Helper()
		resp, body := doJSON(t, ts.Client(), http.MethodGet, ts.URL+path, nil, headers)
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status=%d body=%v", path, resp.StatusCode, body)
		}
		rawJobs, _ := body["jobs"].([]any)
		ids := make([]string, 0, len(rawJobs))
		for _, item := range rawJobs {
			if m, ok := item.(map[string]any); ok {
				id, _ := m["id"].(string)
				ids = append(ids, id)
			}
		}
		return ids
	}

	// 1. Two jobs in the EXACT SAME wall-clock second where the newer job has a SMALLER UUID.
	idFirst := "ffffffff-0000-4000-8000-000000000001"
	idSecond := "00000000-0000-4000-8000-000000000002"

	j1, err := mgr.Submit(jobs.SubmitRequest{
		ID:     idFirst,
		Op:     "lineage/y",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": vcfPath, "_tag": "run1"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), j1.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	setClock(time.Date(2026, 12, 16, 12, 0, 0, 350_000_000, time.UTC))
	j2, err := mgr.Submit(jobs.SubmitRequest{
		ID:     idSecond,
		Op:     "lineage/y",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": vcfPath, "_tag": "run2"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.Wait(context.Background(), j2.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// Guided source lookup must select the newer job (idSecond) despite smaller UUID!
	if got := querySource(); len(got) != 1 || got[0]["id"] != idSecond {
		t.Fatalf("same-second guided source lookup returned %v, want id=%s", got, idSecond)
	}

	// Listings must order older-then-newer and omit all internal sequence/ns fields.
	for _, path := range []string{"/v1/jobs", "/v1/jobs?detail=1", "/api/next/jobs"} {
		assertNoInternalFields(path)
		gotIDs := listJobIDs(path)
		if len(gotIDs) != 2 || gotIDs[0] != idFirst || gotIDs[1] != idSecond {
			t.Fatalf("GET %s ids=%v, want [%s %s]", path, gotIDs, idFirst, idSecond)
		}
	}
	assertNoInternalFields("/v1/jobs/" + idSecond + "?full=1")
	assertNoInternalFields("/v1/jobs?source=" + url.QueryEscape(vcfPath))

	// 2. Restart daemon with wall clock stepped BACKWARDS by 1 hour and submit idThird with an even smaller UUID!
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatal(err)
	}
	setClock(time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC))

	reopened, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		MaxJobs: 4,
		Now:     nowFn,
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = reopened.Close(context.Background()) }()
	var releaseSlowOnce sync.Once
	unblockSlow := func() {
		releaseSlowOnce.Do(func() {
			close(releaseSlow)
		})
	}
	// Registered after reopened.Close so LIFO defer unblocks any waiting slow worker before Close drains it.
	defer unblockSlow()
	srv.UpdateNativeJobManager(reopened, false)

	idThird := "00000000-0000-4000-8000-000000000001"
	j3, err := reopened.Submit(jobs.SubmitRequest{
		ID:     idThird,
		Op:     "lineage/y",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": vcfPath, "_tag": "run3"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := reopened.Wait(context.Background(), j3.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	if got := querySource(); len(got) != 1 || got[0]["id"] != idThird {
		t.Fatalf("post-restart backward-clock guided source lookup returned %v, want id=%s", got, idThird)
	}
	gotIDs := listJobIDs("/v1/jobs")
	if len(gotIDs) != 3 || gotIDs[0] != idFirst || gotIDs[1] != idSecond || gotIDs[2] != idThird {
		t.Fatalf("post-restart GET /v1/jobs ids=%v, want [%s %s %s]", gotIDs, idFirst, idSecond, idThird)
	}

	// 3. Same-second creation order != completion order:
	// idSlow (smaller UUID) created FIRST, finishes SECOND; idFast (larger UUID) created SECOND, finishes FIRST.
	setClock(time.Date(2026, 12, 16, 12, 5, 0, 100_000_000, time.UTC))
	idSlow := "00000000-0000-4000-8000-000000000010"
	idFast := "ffffffff-0000-4000-8000-000000000020"
	slowDir := filepath.Join(allowedDir, "out-slow")
	fastDir := filepath.Join(allowedDir, "out-fast")
	if err := os.MkdirAll(slowDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(fastDir, 0o755); err != nil {
		t.Fatal(err)
	}

	jSlow, err := reopened.Submit(jobs.SubmitRequest{
		ID:           idSlow,
		Op:           "lineage/y",
		Kind:         jobs.KindJob,
		Params:       map[string]any{"input": vcfPath, "_tag": "slow"},
		WriteFolders: []string{slowDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-slowStarted:
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for slow worker %s to start", idSlow)
	}

	setClock(time.Date(2026, 12, 16, 12, 5, 0, 200_000_000, time.UTC))
	jFast, err := reopened.Submit(jobs.SubmitRequest{
		ID:           idFast,
		Op:           "lineage/y",
		Kind:         jobs.KindJob,
		Params:       map[string]any{"input": vcfPath, "_tag": "fast"},
		WriteFolders: []string{fastDir},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := reopened.Wait(context.Background(), jFast.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	setClock(time.Date(2026, 12, 16, 12, 5, 0, 400_000_000, time.UTC))
	unblockSlow()
	if _, err := reopened.Wait(context.Background(), jSlow.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// Guided source lookup must select idSlow (finished later in the same second, despite smaller UUID)!
	if got := querySource(); len(got) != 1 || got[0]["id"] != idSlow {
		t.Fatalf("same-second slow-vs-fast guided source lookup returned %v, want id=%s (finished later)", got, idSlow)
	}
	// Job listing must keep creation order: [..., idSlow, idFast]!
	gotAll := listJobIDs("/v1/jobs")
	if len(gotAll) != 5 || gotAll[3] != idSlow || gotAll[4] != idFast {
		t.Fatalf("same-second slow-vs-fast GET /v1/jobs ids=%v, want tail [%s %s]", gotAll, idSlow, idFast)
	}
}
