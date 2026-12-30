package server

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

// P0 #1 + P2: Inspect actual serialized HTTP REST bodies and live/replayed SSE payloads
// for zero local-path leaks on remote sessions, and full analysis_key / reference_download on desktop.
func TestRemoteNextJobsRESTAndSSEZeroPathLeaks(t *testing.T) {
	t.Parallel()
	base := t.TempDir()
	allowedDir := filepath.Join(base, "allowed")
	refLibDir := filepath.Join(allowedDir, "ref_library")
	if err := os.MkdirAll(refLibDir, 0o700); err != nil {
		t.Fatal(err)
	}

	secrets := []string{
		filepath.ToSlash(filepath.Join(base, "secret", "input_genome.bam")),
		filepath.ToSlash(filepath.Join(base, "secret", "dest_verify.cram")),
		filepath.ToSlash(filepath.Join(base, "secret", "repair_target.fa")),
		filepath.ToSlash(filepath.Join(base, "secret", "resource_file.fa")),
		filepath.ToSlash(filepath.Join(base, "secret", "artifact_source.vcf")),
		filepath.ToSlash(filepath.Join(base, "secret", "manifest.json")),
		refLibDir,
		"Secret Person Name",
	}

	releaseCh := make(chan struct{})
	var releaseOnce sync.Once
	releaseWorker := func() { releaseOnce.Do(func() { close(releaseCh) }) }
	startedCh := make(chan struct{}, 1)
	emitLiveCh := make(chan struct{})
	var emitLiveOnce sync.Once
	emitLive := func() { emitLiveOnce.Do(func() { close(emitLiveCh) }) }
	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
				fmt.Fprintf(stdout, `{"event":"progress","stage":"verify","message":"Verifying %s","fraction":0.25}`+"\n", secrets[1])
				startedCh <- struct{}{}
				<-emitLiveCh
				fmt.Fprintf(stdout, `{"event":"progress","stage":"finalize","message":"Writing %s","fraction":0.75}`+"\n", secrets[1])
				<-releaseCh
				fmt.Fprintf(stdout, `{"event":"result","result":{"status":"error","exit_code":1,"error":{"kind":"failure","code":"input_unavailable","message":"Failed reading %s","repair_op":"ref/index","repair":{"op":"ref/index","path":"%s","params":{"fasta":"%s"}}}}}`+"\n", secrets[0], secrets[2], secrets[2])
				return 1
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir: filepath.Join(base, "state"),
		Allowed:  []string{allowedDir},
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		emitLive()
		releaseWorker()
		_ = mgr.Close(context.Background())
	}()

	// Seed a finished failed job with path-bearing repair, resources, artifact.sources, progress, error.
	code := "input_unavailable"
	failedRec := &jobs.JobRecord{
		Schema:  jobs.RecordSchema,
		ID:      "20261212-110000-rem001",
		Op:      "call/small",
		Kind:    jobs.KindJob,
		Params:  map[string]any{"input": secrets[0], "outdir": allowedDir},
		Status:  jobs.StatusFailed,
		Created: "2026-12-12T11:00:00+00:00",
		Origin:  &jobs.JobOrigin{Surface: "person", People: []string{secrets[7]}},
		Progress: &jobs.JobProgress{
			Stage:   "verify",
			Message: "Checking " + secrets[1],
		},
		Error: &jobs.JobError{
			Kind:     "failure",
			Code:     &code,
			Message:  "Cannot open " + secrets[0],
			RepairOp: "ref/index",
			Repair: &jobs.RepairHint{
				Op:     "ref/index",
				Path:   secrets[2],
				Params: map[string]any{"fasta": secrets[2]},
			},
		},
		Invocation: &jobs.JobInvocation{
			Argv:    []string{"wgse", "call", "small", secrets[0]},
			Shell:   "posix",
			Command: "wgse call small " + secrets[0],
		},
		Result: map[string]any{
			"status":    "error",
			"exit_code": float64(1),
			"manifest":  secrets[5],
			"resources": []any{map[string]any{"role": "ref", "path": secrets[3]}},
			"details":   map[string]any{"conversion": map[string]any{"dest": secrets[1]}},
			"outputs": []any{
				map[string]any{
					"path":   filepath.ToSlash(filepath.Join(base, "secret", "calls.vcf.gz")),
					"role":   "variants",
					"exists": true,
					"artifact": map[string]any{
						"retained": true,
						"sources":  []any{map[string]any{"path": secrets[4]}},
					},
				},
			},
		},
	}
	if err := mgr.History().Save(failedRec); err != nil {
		t.Fatal(err)
	}

	// Seed a guarded reference download job (desktop gets reference_download, remote MUST NOT!).
	dlRec := &jobs.JobRecord{
		Schema:  jobs.RecordSchema,
		ID:      "20261212-110001-ref001",
		Op:      "ref/get",
		Kind:    jobs.KindJob,
		Params:  map[string]any{"genome": "hs38", "ref": refLibDir},
		Status:  jobs.StatusSucceeded,
		Created: "2026-12-12T11:00:01+00:00",
	}
	if err := mgr.History().Save(dlRec); err != nil {
		t.Fatal(err)
	}

	// Start a live running job for SSE replay + live frame payload inspection.
	liveSnap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "reads/convert",
		Kind:   jobs.KindJob,
		Params: map[string]any{"to": "cram", "input": secrets[0]},
		Origin: &jobs.JobOrigin{Surface: "person", People: []string{secrets[7]}},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-startedCh

	// Set up desktop + remote server with fast password crypto.
	crypto := fastTestPasswordCrypto()
	pwHash, err := crypto.Hash("StrongPass123!")
	if err != nil {
		t.Fatal(err)
	}
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: pwHash,
		SessionsFilePath:   filepath.Join(base, "remote-sessions.json"),
		PasswordCrypto:     &crypto,
		NativeJobManager:   mgr,
		SSEKeepalive:       50 * time.Millisecond,
		ExtraHostnames:     []string{"127.0.0.1"},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	desktopTS, _ := startDesktopTestServer(t, srv)
	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	defer remoteTS.Close()

	// Authenticate remote session.
	remoteClient := remoteTS.Client()
	loginResp, _ := doJSON(t, remoteClient, http.MethodPost, remoteTS.URL+"/api/remote-access/login", map[string]any{
		"password": "StrongPass123!",
	}, nil)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login status=%d", loginResp.StatusCode)
	}
	var sessionCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}

	assertNoSecretInBody := func(label, body string) {
		t.Helper()
		for _, sec := range secrets {
			encoded, err := json.Marshal(sec)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(body, sec) || strings.Contains(body, string(encoded[1:len(encoded)-1])) {
				t.Fatalf("%s leaked secret %q in wire body:\n%s", label, sec, body)
			}
		}
	}

	// 1. Remote GET /api/next/jobs (list) -> zero local paths!
	listReq, _ := http.NewRequest(http.MethodGet, remoteTS.URL+"/api/next/jobs", nil)
	listReq.Header.Set("Cookie", sessionCookie)
	listResp, err := remoteClient.Do(listReq)
	if err != nil {
		t.Fatal(err)
	}
	listRaw, _ := io.ReadAll(listResp.Body)
	listResp.Body.Close()
	if listResp.StatusCode != http.StatusOK {
		t.Fatalf("remote list status=%d body=%s", listResp.StatusCode, string(listRaw))
	}
	assertNoSecretInBody("remote GET /api/next/jobs", string(listRaw))

	// 2. Remote GET /api/next/jobs/{id}?full=1 (single job) -> zero local paths!
	detReq, _ := http.NewRequest(http.MethodGet, remoteTS.URL+"/api/next/jobs/"+failedRec.ID+"?full=1", nil)
	detReq.Header.Set("Cookie", sessionCookie)
	detResp, err := remoteClient.Do(detReq)
	if err != nil {
		t.Fatal(err)
	}
	detRaw, _ := io.ReadAll(detResp.Body)
	detResp.Body.Close()
	if detResp.StatusCode != http.StatusOK {
		t.Fatalf("remote detail status=%d body=%s", detResp.StatusCode, string(detRaw))
	}
	assertNoSecretInBody("remote GET /api/next/jobs/{id}?full=1", string(detRaw))

	// 3. Desktop GET /api/next/jobs DOES include analysis_key + guarded reference_download!
	deskResp, deskBody := doJSON(t, desktopTS.Client(), http.MethodGet, desktopTS.URL+"/api/next/jobs", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
	})
	if deskResp.StatusCode != http.StatusOK {
		t.Fatalf("desktop list status=%d body=%v", deskResp.StatusCode, deskBody)
	}
	var sawAnalysisKey, sawRefDownload bool
	for _, rawItem := range deskBody["jobs"].([]any) {
		item := rawItem.(map[string]any)
		if item["id"] == failedRec.ID && item["analysis_key"] != nil && item["analysis_key"] != "" {
			sawAnalysisKey = true
		}
		if item["id"] == dlRec.ID {
			if rd, ok := item["reference_download"].(map[string]any); ok && rd["code"] == "hs38" && rd["library"] == refLibDir {
				sawRefDownload = true
			}
		}
	}
	if !sawAnalysisKey {
		t.Fatalf("desktop GET /api/next/jobs missing analysis_key: %v", deskBody)
	}
	if !sawRefDownload {
		t.Fatalf("desktop GET /api/next/jobs missing reference_download: %v", deskBody)
	}

	// 4. Remote SSE (both per-job and global) — capture BOTH replayed AND live frames and inspect EVERY payload byte!
	sseCtx, sseCancel := context.WithCancel(context.Background())
	defer sseCancel()

	reqPerJob, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, remoteTS.URL+"/api/next/jobs/"+liveSnap.ID()+"/events", nil)
	reqPerJob.Header.Set("Cookie", sessionCookie)
	respPerJob, err := remoteClient.Do(reqPerJob)
	if err != nil {
		t.Fatal(err)
	}
	defer respPerJob.Body.Close()

	reqGlobal, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, remoteTS.URL+"/api/next/jobs/events", nil)
	reqGlobal.Header.Set("Cookie", sessionCookie)
	respGlobal, err := remoteClient.Do(reqGlobal)
	if err != nil {
		t.Fatal(err)
	}
	defer respGlobal.Body.Close()

	var perJobBuf, globalBuf strings.Builder
	perJobDone := make(chan struct{})
	perJobFinalize := make(chan struct{})
	globalDone := make(chan struct{})
	globalGotTerminal := make(chan struct{})
	go func() {
		defer close(perJobDone)
		sc := bufio.NewScanner(respPerJob.Body)
		signaled := false
		for sc.Scan() {
			line := sc.Text()
			if !signaled && strings.Contains(line, `"stage":"finalize"`) {
				signaled = true
				close(perJobFinalize)
			}
			perJobBuf.WriteString(line)
			perJobBuf.WriteByte('\n')
		}
	}()
	go func() {
		defer close(globalDone)
		sc := bufio.NewScanner(respGlobal.Body)
		signaled := false
		for sc.Scan() {
			line := sc.Text()
			globalBuf.WriteString(line)
			globalBuf.WriteByte('\n')
			if !signaled && strings.Contains(line, `"status":"failed"`) {
				signaled = true
				close(globalGotTerminal)
			}
		}
	}()

	// Trigger live progress + terminal error frames while both remote SSE streams are connected.
	emitLive()
	select {
	case <-perJobFinalize:
	case <-time.After(5 * time.Second):
		t.Fatal("remote per-job SSE did not receive finalize frame")
	}
	releaseWorker()

	select {
	case <-perJobDone:
	case <-time.After(5 * time.Second):
		t.Fatalf("remote per-job SSE did not close on terminal status")
	}
	select {
	case <-globalGotTerminal:
	case <-time.After(5 * time.Second):
		t.Fatalf("remote global SSE did not receive live terminal frame")
	}
	sseCancel()
	<-globalDone

	perJobWire := perJobBuf.String()
	globalWire := globalBuf.String()
	assertNoSecretInBody("remote per-job SSE (replay+live)", perJobWire)
	assertNoSecretInBody("remote global SSE (replay+live)", globalWire)
	if !strings.Contains(perJobWire, `"stage":"finalize"`) {
		t.Fatalf("remote per-job SSE missing expected live stage frame: %s", perJobWire)
	}
	if !strings.Contains(globalWire, `"code":"input_unavailable"`) {
		t.Fatalf("remote global SSE missing safe error code: %s", globalWire)
	}
}

// P1 #13: Native SSE streams disconnect when workspace switches with cancelExistingStreams=true,
// and subsequent requests use the newly installed NativeJobManager.
func TestNativeSSEDisconnectsOnWorkspaceSwitchWithCancel(t *testing.T) {
	t.Parallel()
	releaseCh := make(chan struct{})
	startedCh := make(chan struct{}, 2)
	makeMgr := func() *jobs.Manager {
		mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
			StateDir: t.TempDir(),
			Spawner: &serverFakeSpawner{
				handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
					return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
						fmt.Fprintln(stdout, `{"event":"progress","stage":"work","message":"running"}`)
						startedCh <- struct{}{}
						select {
						case <-releaseCh:
						case <-termCh:
						}
						return 0
					})
				},
			},
		}))
		if err != nil {
			t.Fatal(err)
		}
		return mgr
	}

	mgr1 := makeMgr()
	defer mgr1.Close(context.Background())
	mgr2 := makeMgr()
	defer mgr2.Close(context.Background())
	defer close(releaseCh)

	j1, err := mgr1.Submit(jobs.SubmitRequest{Op: "call/small", Kind: jobs.KindJob})
	if err != nil {
		t.Fatal(err)
	}
	<-startedCh

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr1,
		SSEKeepalive:     50 * time.Millisecond,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	openStream := func(path string) (chan struct{}, func()) {
		req, _ := http.NewRequest(http.MethodGet, ts.URL+path, nil)
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp, err := ts.Client().Do(req)
		if err != nil {
			t.Fatalf("open %s: %v", path, err)
		}
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("open %s status=%d", path, resp.StatusCode)
		}
		br := bufio.NewReader(resp.Body)
		if _, err := br.ReadString('\n'); err != nil {
			t.Fatalf("read first SSE line %s: %v", path, err)
		}
		done := make(chan struct{})
		go func() {
			_, _ = io.Copy(io.Discard, br)
			close(done)
		}()
		return done, func() { _ = resp.Body.Close() }
	}

	c1, cl1 := openStream("/v1/jobs/events")
	defer cl1()
	c2, cl2 := openStream("/v1/jobs/" + j1.ID() + "/events")
	defer cl2()
	c3, cl3 := openStream("/api/next/jobs/events")
	defer cl3()
	c4, cl4 := openStream("/api/next/jobs/" + j1.ID() + "/events")
	defer cl4()

	// Switch workspace with cancelExistingStreams=true and install mgr2!
	srv.UpdateNativeJobManager(mgr2, true)

	for name, ch := range map[string]chan struct{}{
		"/v1/jobs/events":        c1,
		"/v1/jobs/{id}/events":   c2,
		"/api/next/jobs/events":  c3,
		"/api/next/jobs/{id}/ev": c4,
	} {
		select {
		case <-ch:
		case <-time.After(2 * time.Second):
			t.Fatalf("native stream %s did not disconnect on workspace switch", name)
		}
	}

	// Verify subsequent REST calls now hit mgr2 (where j1 does not exist).
	getResp, _ := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs/"+j1.ID(), nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
	})
	if getResp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected 404 from new workspace manager mgr2, got %d", getResp.StatusCode)
	}
}

// P1 #14: Next log preview forces tail=200&max_bytes=262144 + X-WGSE-Full-Log ticket,
// /next-job-log/{id}/{ticket} streams full download, and /v1 raw=1/HEAD supports byte ranges.
func TestNativeLogNextPreviewTicketFullDownloadAndV1RawRange(t *testing.T) {
	t.Parallel()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir()}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	rec := &jobs.JobRecord{
		Schema:  jobs.RecordSchema,
		ID:      "20261212-130000-log001",
		Op:      "info/quick",
		Kind:    jobs.KindQuery,
		Params:  map[string]any{},
		Status:  jobs.StatusSucceeded,
		Created: "2026-12-12T13:00:00+00:00",
	}
	if err := mgr.History().Save(rec); err != nil {
		t.Fatal(err)
	}

	// Write a >300 KiB log with CRLF endings and 300 lines so preview MUST truncate.
	var sb strings.Builder
	for i := 0; i < 300; i++ {
		fmt.Fprintf(&sb, "line-%03d-%s\r\n", i, strings.Repeat("x", 1100))
	}
	rawLog := sb.String()
	if err := os.WriteFile(filepath.Join(mgr.JobsDir(), rec.ID+".log"), []byte(rawLog), 0o600); err != nil {
		t.Fatal(err)
	}

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	// 1. Next preview MUST ignore caller tail=0&max_bytes=9999999, enforce 262144-byte cap, and emit X-WGSE-Full-Log.
	req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+rec.ID+"/log?tail=0&max_bytes=9999999", nil)
	req.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp, err := ts.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	prevBody, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("Next log preview status=%d", resp.StatusCode)
	}
	if resp.Header.Get("X-WGSE-Log-Truncated") != "1" {
		t.Fatalf("expected X-WGSE-Log-Truncated=1, got %q", resp.Header.Get("X-WGSE-Log-Truncated"))
	}
	if int64(len(prevBody)) > nextLogPreviewMaxBytes {
		t.Fatalf("Next log preview exceeded 256 KiB cap: got %d bytes", len(prevBody))
	}
	fullLogURL := resp.Header.Get("X-WGSE-Full-Log")
	if !strings.HasPrefix(fullLogURL, "/next-job-log/"+rec.ID+"/") {
		t.Fatalf("missing/invalid X-WGSE-Full-Log header: %q", fullLogURL)
	}

	// 2. Download full log using the issued ticket -> gets entire normalized log as attachment.
	dlReq, _ := http.NewRequest(http.MethodGet, ts.URL+fullLogURL, nil)
	dlReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	dlResp, err := ts.Client().Do(dlReq)
	if err != nil {
		t.Fatal(err)
	}
	dlBody, _ := io.ReadAll(dlResp.Body)
	dlResp.Body.Close()
	if dlResp.StatusCode != http.StatusOK {
		t.Fatalf("full log download status=%d body=%s", dlResp.StatusCode, string(dlBody))
	}
	if !strings.Contains(dlResp.Header.Get("Content-Disposition"), rec.ID+".log") {
		t.Fatalf("missing attachment Content-Disposition: %q", dlResp.Header.Get("Content-Disposition"))
	}
	if !strings.HasPrefix(string(dlBody), "line-000-") || !strings.Contains(string(dlBody), "line-299-") {
		t.Fatalf("full log download incomplete: len=%d", len(dlBody))
	}

	// Tampered ticket must return 404.
	badReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/next-job-log/"+rec.ID+"/"+strings.Repeat("A", 43), nil)
	badReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	badResp, err := ts.Client().Do(badReq)
	if err != nil {
		t.Fatal(err)
	}
	badResp.Body.Close()
	if badResp.StatusCode != http.StatusNotFound {
		t.Fatalf("tampered log ticket status=%d, want 404", badResp.StatusCode)
	}

	// 3. /v1/jobs/{id}/log?raw=1 (GET + Range + HEAD + invalid query).
	rawReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/"+rec.ID+"/log?raw=1", nil)
	rawReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	rawReq.Header.Set("Range", "bytes=0-19")
	rawResp, err := ts.Client().Do(rawReq)
	if err != nil {
		t.Fatal(err)
	}
	rawChunk, _ := io.ReadAll(rawResp.Body)
	rawResp.Body.Close()
	if rawResp.StatusCode != http.StatusPartialContent {
		t.Fatalf("raw range status=%d, want 206", rawResp.StatusCode)
	}
	if rawResp.Header.Get("Content-Type") != "application/octet-stream" {
		t.Fatalf("raw Content-Type=%q, want application/octet-stream", rawResp.Header.Get("Content-Type"))
	}
	if rawResp.Header.Get("ETag") == "" || rawResp.Header.Get("Accept-Ranges") != "bytes" {
		t.Fatalf("raw missing ETag/Accept-Ranges: etag=%q accept-ranges=%q", rawResp.Header.Get("ETag"), rawResp.Header.Get("Accept-Ranges"))
	}
	if string(rawChunk) != rawLog[:20] {
		t.Fatalf("raw range bytes = %q, want %q", string(rawChunk), rawLog[:20])
	}

	headReq, _ := http.NewRequest(http.MethodHead, ts.URL+"/v1/jobs/"+rec.ID+"/log?raw=1", nil)
	headReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	headResp, err := ts.Client().Do(headReq)
	if err != nil {
		t.Fatal(err)
	}
	headBody, _ := io.ReadAll(headResp.Body)
	headResp.Body.Close()
	if headResp.StatusCode != http.StatusOK || len(headBody) != 0 {
		t.Fatalf("HEAD raw=1 status=%d bodyLen=%d", headResp.StatusCode, len(headBody))
	}

	// HEAD without raw=1 and raw=1 combined with tail must return 400 usage.
	for _, bad := range []struct{ method, url string }{
		{http.MethodHead, ts.URL + "/v1/jobs/" + rec.ID + "/log"},
		{http.MethodGet, ts.URL + "/v1/jobs/" + rec.ID + "/log?raw=1&tail=10"},
	} {
		r, _ := http.NewRequest(bad.method, bad.url, nil)
		r.Header.Set(auth.APITokenHeader, testDesktopToken)
		res, err := ts.Client().Do(r)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
		if res.StatusCode != http.StatusBadRequest {
			t.Fatalf("%s %s status=%d, want 400", bad.method, bad.url, res.StatusCode)
		}
	}
}

// P1 #15: Native router does not intercept POST /v1/jobs/analysis-batch or GET /v1/jobs?source=...
func TestNativeV1RouterPreservesAnalysisBatchAndSourceQueryProxy(t *testing.T) {
	t.Parallel()
	var batchHits, sourceHits atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer upstream-secret" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost && r.URL.Path == "/v1/jobs/analysis-batch" {
			batchHits.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{"batch": "proxied", "jobs": []any{}})
			return
		}
		if r.Method == http.MethodGet && r.URL.Path == "/v1/jobs" && r.URL.Query().Get("source") != "" {
			sourceHits.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{"jobs": []any{map[string]any{"id": "source-matched-1"}}})
			return
		}
		http.NotFound(w, r)
	}))
	defer upstream.Close()
	upURL, _ := url.Parse(upstream.URL)

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: t.TempDir()}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		UpstreamURL:      upURL,
		UpstreamToken:    "upstream-secret",
		NativeJobManager: mgr,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	headers := map[string]string{auth.APITokenHeader: testDesktopToken}

	// POST /v1/jobs/analysis-batch MUST fall through to upstream proxy!
	batchResp, batchBody := doJSON(t, ts.Client(), http.MethodPost, ts.URL+"/v1/jobs/analysis-batch", map[string]any{
		"jobs": []any{},
	}, headers)
	if batchResp.StatusCode != http.StatusOK || batchBody["batch"] != "proxied" || batchHits.Load() != 1 {
		t.Fatalf("POST /v1/jobs/analysis-batch was intercepted instead of proxied: status=%d body=%v hits=%d", batchResp.StatusCode, batchBody, batchHits.Load())
	}

	// GET /v1/jobs?source=... MUST fall through to upstream proxy!
	srcResp, srcBody := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs?source=/allowed/sample.bam", nil, headers)
	if srcResp.StatusCode != http.StatusOK || sourceHits.Load() != 1 {
		t.Fatalf("GET /v1/jobs?source=... was intercepted instead of proxied: status=%d body=%v hits=%d", srcResp.StatusCode, srcBody, sourceHits.Load())
	}
	srcJobs, _ := srcBody["jobs"].([]any)
	if len(srcJobs) != 1 || srcJobs[0].(map[string]any)["id"] != "source-matched-1" {
		t.Fatalf("unexpected source query response: %v", srcBody)
	}

	// Plain GET /v1/jobs (without source) is STILL served natively (upstream not hit).
	plainResp, plainBody := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/v1/jobs", nil, headers)
	if plainResp.StatusCode != http.StatusOK || sourceHits.Load() != 1 {
		t.Fatalf("plain GET /v1/jobs failed: status=%d body=%v", plainResp.StatusCode, plainBody)
	}
}
