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
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

type serverFakeWorker struct {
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

func newServerFakeWorker(run func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int) *serverFakeWorker {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	w := &serverFakeWorker{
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

func (w *serverFakeWorker) PID() int              { return 42424 }
func (w *serverFakeWorker) Stdin() io.WriteCloser { return w.inW }
func (w *serverFakeWorker) Stdout() io.ReadCloser { return w.outR }
func (w *serverFakeWorker) Wait() (int, string, error) {
	<-w.doneCh
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.exitCode, "", nil
}
func (w *serverFakeWorker) Terminate(_ context.Context, _ time.Duration) error {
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

type serverFakeSpawner struct {
	handler func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess
}

func (s *serverFakeSpawner) Spawn(_ context.Context, spec jobs.WorkerLaunchSpec) (jobs.WorkerProcess, error) {
	return s.handler(spec), nil
}

func TestNativeV1JobsRoutesCancelSSEAndNoWorkspaceLock(t *testing.T) {
	t.Parallel()
	releaseCh := make(chan struct{})
	startedCh := make(chan string, 8)

	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(req jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				fmt.Fprintln(stdout, `{"event":"invocation","invocation":{"argv":["wgse","call","small"],"shell":"posix","command":"wgse call small"}}`)
				fmt.Fprintln(stdout, `{"event":"progress","stage":"running","step":"call","message":"working","fraction":0.25,"working_copy":{"bytes":2048,"idle_hours":24}}`)
				fmt.Fprintln(stdout, "non-json diagnostic line")
				startedCh <- spec.JobID

				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()

				select {
				case <-releaseCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"outputs":[{"path":"/data/sample.vcf.gz","exists":true}],"provenance":{"host":"local"},"schema":"wgsextract.result/1"}}`)
					return 0
				case <-cancelCh:
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"cancelled","exit_code":130,"error":{"kind":"cancelled","message":"Cancelled by user"}}}`)
					return 130
				case <-termCh:
					return 137
				}
			})
		},
	}

	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:    t.TempDir(),
		MaxJobs:     2,
		CancelGrace: 2 * time.Second,
		Spawner:     spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{
		APIToken:         testDesktopToken,
		NativeJobManager: mgr,
		SSEKeepalive:     40 * time.Millisecond,
		SSEWriteTimeout:  2 * time.Second,
	})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()

	ts, _ := startDesktopTestServer(t, srv)
	client := ts.Client()
	desktopHeaders := map[string]string{
		auth.APITokenHeader:     testDesktopToken,
		"X-WGSE-Job-Inputs":     "1",
		"X-WGSE-Job-Invocation": "1",
	}

	// Submit two running jobs directly through the native manager.
	j1, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "call/small",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": filepath.Join(t.TempDir(), "s1.bam"), "caller": "deepvariant"},
		Origin: &jobs.JobOrigin{Surface: "person", People: []string{"Bob"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-startedCh

	j2, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "call/small",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": filepath.Join(t.TempDir(), "s2.bam")},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-startedCh

	// Open BOTH per-job SSE (/v1/jobs/{id}/events) and global SSE (/v1/jobs/events) streams concurrently.
	sseCtx, sseCancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer sseCancel()

	perJobReq, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, ts.URL+"/v1/jobs/"+j1.ID()+"/events", nil)
	perJobReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	perJobResp, err := client.Do(perJobReq)
	if err != nil {
		t.Fatalf("GET /v1/jobs/{id}/events: %v", err)
	}
	defer perJobResp.Body.Close()
	if perJobResp.StatusCode != http.StatusOK || !strings.HasPrefix(perJobResp.Header.Get("Content-Type"), "text/event-stream") {
		t.Fatalf("unexpected SSE response: status=%d ct=%q", perJobResp.StatusCode, perJobResp.Header.Get("Content-Type"))
	}

	globalReq, _ := http.NewRequestWithContext(sseCtx, http.MethodGet, ts.URL+"/v1/jobs/events", nil)
	globalReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	globalResp, err := client.Do(globalReq)
	if err != nil {
		t.Fatalf("GET /v1/jobs/events: %v", err)
	}
	defer globalResp.Body.Close()
	if globalResp.StatusCode != http.StatusOK {
		t.Fatalf("global SSE status = %d, want 200", globalResp.StatusCode)
	}

	// Read the first SSE event from both streams so we know both handlers are actively streaming.
	perJobReader := bufio.NewReader(perJobResp.Body)
	globalReader := bufio.NewReader(globalResp.Body)
	if line, err := perJobReader.ReadString('\n'); err != nil || !strings.HasPrefix(line, "id:") {
		t.Fatalf("expected initial per-job SSE id line, got %q err=%v", line, err)
	}
	if line, err := globalReader.ReadString('\n'); err != nil || !strings.HasPrefix(line, "event:") {
		t.Fatalf("expected initial global SSE replay frame, got %q err=%v", line, err)
	}

	// #2648 verification: UpdateWorkspace MUST complete immediately while SSE streams are open!
	newUp, _ := url.Parse("http://127.0.0.1:19999")
	swapStart := time.Now()
	if _, err := srv.UpdateWorkspace(newUp, testUpstreamToken, false); err != nil {
		t.Fatalf("UpdateWorkspace while SSE open: %v", err)
	}
	if elapsed := time.Since(swapStart); elapsed > 200*time.Millisecond {
		t.Fatalf("UpdateWorkspace took %v while SSE open; SSE must NOT hold workspace lock (#2648)", elapsed)
	}

	// Cancel j1 via POST /v1/jobs/{id}/cancel!
	cancelResp, cancelBody := doJSON(t, client, http.MethodPost, ts.URL+"/v1/jobs/"+j1.ID()+"/cancel", map[string]any{}, desktopHeaders)
	if cancelResp.StatusCode != http.StatusAccepted && cancelResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /v1/jobs/{id}/cancel status=%d body=%v", cancelResp.StatusCode, cancelBody)
	}

	// Per-job SSE stream must emit terminal cancelled event and close automatically!
	allPerJob, err := io.ReadAll(perJobResp.Body)
	if err != nil {
		t.Fatalf("reading per-job SSE to completion: %v", err)
	}
	if !strings.Contains(string(allPerJob), `"status":"cancelled"`) {
		t.Fatalf("per-job SSE missing terminal cancelled status:\n%s", string(allPerJob))
	}

	// Let j2 finish cleanly.
	close(releaseCh)
	if _, err := mgr.Wait(context.Background(), j2.ID(), 5*time.Second); err != nil {
		t.Fatal(err)
	}

	// Verify GET /v1/jobs?detail=1 and GET /v1/jobs/{id}?full=1 return full desktop fields.
	listResp, listBody := doJSON(t, client, http.MethodGet, ts.URL+"/v1/jobs?detail=1", nil, desktopHeaders)
	if listResp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/jobs?detail=1 status=%d", listResp.StatusCode)
	}
	jobList, _ := listBody["jobs"].([]any)
	if len(jobList) != 2 {
		t.Fatalf("expected 2 jobs in detail listing, got %d", len(jobList))
	}

	fullResp, fullBody := doJSON(t, client, http.MethodGet, ts.URL+"/v1/jobs/"+j2.ID()+"?full=1", nil, desktopHeaders)
	if fullResp.StatusCode != http.StatusOK {
		t.Fatalf("GET /v1/jobs/{id}?full=1 status=%d", fullResp.StatusCode)
	}
	if _, hasParams := fullBody["params"]; !hasParams {
		t.Fatalf("desktop full view missing params: %+v", fullBody)
	}
	if _, hasInv := fullBody["invocation"]; !hasInv {
		t.Fatalf("desktop full view missing invocation: %+v", fullBody)
	}

	// Verify GET /v1/jobs/{id}/log returns captured output and X-WGSE-Log-Truncated header.
	logReq, _ := http.NewRequest(http.MethodGet, ts.URL+"/v1/jobs/"+j2.ID()+"/log?tail=50", nil)
	logReq.Header.Set(auth.APITokenHeader, testDesktopToken)
	logResp, err := client.Do(logReq)
	if err != nil {
		t.Fatal(err)
	}
	logBytes, _ := io.ReadAll(logResp.Body)
	logResp.Body.Close()
	if logResp.StatusCode != http.StatusOK || logResp.Header.Get("X-WGSE-Log-Truncated") == "" {
		t.Fatalf("GET /v1/jobs/{id}/log status=%d hdr=%q", logResp.StatusCode, logResp.Header.Get("X-WGSE-Log-Truncated"))
	}
	if !strings.Contains(string(logBytes), "non-json diagnostic line") {
		t.Fatalf("log missing expected stdout line: %q", string(logBytes))
	}

	// Verify DELETE /v1/job-history/{id} removes finished j1.
	delResp, delBody := doJSON(t, client, http.MethodDelete, ts.URL+"/v1/job-history/"+j1.ID(), nil, desktopHeaders)
	if delResp.StatusCode != http.StatusOK {
		t.Fatalf("DELETE /v1/job-history/{id} status=%d body=%v", delResp.StatusCode, delBody)
	}
	removedList, _ := delBody["removed"].([]any)
	if len(removedList) != 1 || removedList[0] != j1.ID() {
		t.Fatalf("unexpected removed list: %v", removedList)
	}

	sseCancel()
}

func TestRemoteSessionRedactionAndRevocationDisconnectsNativeSSE(t *testing.T) {
	t.Parallel()
	startedCh := make(chan string, 4)
	releaseCh := make(chan struct{})
	defer close(releaseCh)

	spawner := &serverFakeSpawner{
		handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
			return newServerFakeWorker(func(_ jobs.WorkerRequest, stdin io.Reader, stdout io.Writer, termCh <-chan struct{}) int {
				fmt.Fprintln(stdout, `{"event":"invocation","invocation":{"argv":["wgse","secret"],"shell":"posix","command":"wgse secret"}}`)
				fmt.Fprintln(stdout, `{"event":"progress","stage":"running","step":"work","message":"busy","fraction":0.5}`)
				startedCh <- spec.JobID
				cancelCh := make(chan struct{})
				go func() {
					_, _ = io.Copy(io.Discard, stdin)
					close(cancelCh)
				}()
				select {
				case <-releaseCh:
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
		StateDir:    t.TempDir(),
		MaxJobs:     1,
		CancelGrace: time.Second,
		Spawner:     spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	crypto := fastTestPasswordCrypto()
	passHash, err := crypto.Hash("StrongPass123!")
	if err != nil {
		t.Fatal(err)
	}
	sessionsFile := filepath.Join(t.TempDir(), "remote-sessions.json")
	srv, err := New(Config{
		APIToken:           testDesktopToken,
		RemotePasswordHash: passHash,
		SessionsFilePath:   sessionsFile,
		PasswordCrypto:     &crypto,
		NativeJobManager:   mgr,
		SSEKeepalive:       50 * time.Millisecond,
		SSEWriteTimeout:    2 * time.Second,
		ExtraHostnames:     []string{"127.0.0.1"},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// Start desktop server AND a tagged remote-listener server (just like dual-listener production mode).
	desktopTS, _ := startDesktopTestServer(t, srv)
	remoteTS := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		srv.Handler().ServeHTTP(w, auth.WithRemoteListener(r))
	}))
	defer remoteTS.Close()

	// Seed a finished job with sensitive local paths & a running job for SSE.
	finishedPath := filepath.Join(t.TempDir(), "private_sample.bam")
	if err := os.WriteFile(finishedPath, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	secretRec := &jobs.JobRecord{
		Schema:   jobs.RecordSchema,
		ID:       "20260102-120000-secret",
		Op:       "call/small",
		Kind:     jobs.KindJob,
		Params:   map[string]any{"input": finishedPath, "caller": "deepvariant"},
		Status:   jobs.StatusSucceeded,
		Created:  "2026-01-02T12:00:00+00:00",
		Finished: func() *string { s := "2026-01-02T12:01:00+00:00"; return &s }(),
		Result: map[string]any{
			"status":     "ok",
			"manifest":   "/secret/local/manifest.json",
			"provenance": map[string]any{"user": "localuser"},
			"outputs": []any{
				map[string]any{"path": "/secret/local/out.vcf.gz", "exists": true},
			},
		},
		Invocation: &jobs.JobInvocation{Argv: []string{"wgse"}, Shell: "posix", Command: "wgse --secret"},
		Origin:     &jobs.JobOrigin{Surface: "person", People: []string{"Private Person"}},
	}
	if err := mgr.History().Save(secretRec); err != nil {
		t.Fatal(err)
	}

	runningSnap, err := mgr.Submit(jobs.SubmitRequest{
		Op:     "call/small",
		Kind:   jobs.KindJob,
		Params: map[string]any{"input": finishedPath},
		Origin: &jobs.JobOrigin{Surface: "person", People: []string{"Private Person"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-startedCh

	// Log in on the remote listener to obtain a real wgse_session cookie.
	remoteClient := remoteTS.Client()
	loginResp, loginBody := doJSON(t, remoteClient, http.MethodPost, remoteTS.URL+"/api/remote-access/login", map[string]any{
		"password": "StrongPass123!",
	}, nil)
	if loginResp.StatusCode != http.StatusOK {
		t.Fatalf("remote login status=%d body=%v", loginResp.StatusCode, loginBody)
	}
	var sessionCookie string
	for _, c := range loginResp.Cookies() {
		if c.Name == auth.RemoteSessionCookie {
			sessionCookie = c.Name + "=" + c.Value
		}
	}
	if sessionCookie == "" {
		t.Fatalf("remote login did not return %s cookie", auth.RemoteSessionCookie)
	}
	sessionObj, _ := loginBody["session"].(map[string]any)
	sessionID, _ := sessionObj["id"].(string)
	if sessionID == "" {
		t.Fatalf("remote login missing session.id: %v", loginBody)
	}

	remoteHeaders := map[string]string{"Cookie": sessionCookie}

	// Remote GET /api/next/jobs/{id}?full=1 MUST stay redacted!
	getResp, getBody := doJSON(t, remoteClient, http.MethodGet, remoteTS.URL+"/api/next/jobs/"+secretRec.ID+"?full=1", nil, remoteHeaders)
	if getResp.StatusCode != http.StatusOK {
		t.Fatalf("remote GET job status=%d body=%v", getResp.StatusCode, getBody)
	}
	if _, has := getBody["params"]; has {
		t.Fatalf("remote GET job leaked params: %v", getBody)
	}
	if _, has := getBody["invocation"]; has {
		t.Fatalf("remote GET job leaked invocation: %v", getBody)
	}
	if _, has := getBody["inputs"]; has {
		t.Fatalf("remote GET job leaked inputs: %v", getBody)
	}
	if origin, ok := getBody["origin"].(map[string]any); ok {
		if _, hasPeople := origin["people"]; hasPeople {
			t.Fatalf("remote GET job leaked origin.people: %v", origin)
		}
	}
	if res, ok := getBody["result"].(map[string]any); ok {
		if _, hasProv := res["provenance"]; hasProv {
			t.Fatalf("remote GET job leaked provenance: %v", res)
		}
		if _, hasManifest := res["manifest"]; hasManifest {
			t.Fatalf("remote GET job leaked manifest: %v", res)
		}
		if outs, ok := res["outputs"].([]any); ok && len(outs) == 1 {
			o := outs[0].(map[string]any)
			if _, hasPath := o["path"]; hasPath {
				t.Fatalf("remote GET job leaked output path: %v", o)
			}
			if o["name"] != "out.vcf.gz" {
				t.Fatalf("remote GET job expected output basename out.vcf.gz, got %v", o["name"])
			}
		}
	}

	// Remote DELETE /api/next/jobs/{id} and GET /api/next/jobs/{id}/log MUST be rejected with 403.
	delResp, _ := doJSON(t, remoteClient, http.MethodDelete, remoteTS.URL+"/api/next/jobs/"+runningSnap.ID(), nil, remoteHeaders)
	if delResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote DELETE job status=%d, want 403", delResp.StatusCode)
	}
	logResp, _ := doJSON(t, remoteClient, http.MethodGet, remoteTS.URL+"/api/next/jobs/"+runningSnap.ID()+"/log", nil, remoteHeaders)
	if logResp.StatusCode != http.StatusForbidden {
		t.Fatalf("remote GET job log status=%d, want 403", logResp.StatusCode)
	}

	// Open live per-job AND global SSE streams using the remote session cookie.
	sseReq1, _ := http.NewRequest(http.MethodGet, remoteTS.URL+"/api/next/jobs/"+runningSnap.ID()+"/events", nil)
	sseReq1.Header.Set("Cookie", sessionCookie)
	sseResp1, err := remoteClient.Do(sseReq1)
	if err != nil {
		t.Fatalf("remote per-job SSE connect: %v", err)
	}
	defer sseResp1.Body.Close()
	if sseResp1.StatusCode != http.StatusOK {
		t.Fatalf("remote per-job SSE status=%d, want 200", sseResp1.StatusCode)
	}

	sseReq2, _ := http.NewRequest(http.MethodGet, remoteTS.URL+"/api/next/jobs/events", nil)
	sseReq2.Header.Set("Cookie", sessionCookie)
	sseResp2, err := remoteClient.Do(sseReq2)
	if err != nil {
		t.Fatalf("remote global SSE connect: %v", err)
	}
	defer sseResp2.Body.Close()
	if sseResp2.StatusCode != http.StatusOK {
		t.Fatalf("remote global SSE status=%d, want 200", sseResp2.StatusCode)
	}

	// Read first line from each stream to ensure both are actively registered in SessionStore.TrackStream.
	r1 := bufio.NewReader(sseResp1.Body)
	r2 := bufio.NewReader(sseResp2.Body)
	if _, err := r1.ReadString('\n'); err != nil {
		t.Fatalf("read initial per-job SSE line: %v", err)
	}
	if _, err := r2.ReadString('\n'); err != nil {
		t.Fatalf("read initial global SSE line: %v", err)
	}

	// Drain both streams in background and measure disconnect after session revocation.
	closed1 := make(chan struct{})
	closed2 := make(chan struct{})
	go func() {
		_, _ = io.Copy(io.Discard, r1)
		close(closed1)
	}()
	go func() {
		_, _ = io.Copy(io.Discard, r2)
		close(closed2)
	}()

	// Revoke the remote session from the desktop loopback server!
	revResp, revBody := doJSON(t, desktopTS.Client(), http.MethodPost, desktopTS.URL+"/api/remote-access/sessions/revoke", map[string]any{
		"id": sessionID,
	}, map[string]string{auth.APITokenHeader: testDesktopToken})
	if revResp.StatusCode != http.StatusOK {
		t.Fatalf("revoke session status=%d body=%v", revResp.StatusCode, revBody)
	}

	// BOTH remote SSE streams MUST disconnect immediately while the job is still running!
	for name, ch := range map[string]chan struct{}{"per-job SSE": closed1, "global SSE": closed2} {
		select {
		case <-ch:
		case <-time.After(2 * time.Second):
			t.Fatalf("%s did not disconnect after remote session revocation", name)
		}
	}
}

func TestNativeNextLogIncrementalRange(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:    stateDir,
		MaxJobs:     1,
		CancelGrace: time.Second,
		Spawner: &serverFakeSpawner{
			handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				})
			},
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	snap, err := mgr.Submit(jobs.SubmitRequest{Op: "qc/coverage"})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	jobID := snap.ID()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if got, gerr := mgr.Get(jobID); gerr == nil && got.Done() {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	logPath := filepath.Join(stateDir, "jobs", jobID+".log")
	if err := os.WriteFile(logPath, []byte("line one\n"), 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	req1, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req1.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp1, err := ts.Client().Do(req1)
	if err != nil {
		t.Fatalf("GET initial log: %v", err)
	}
	body1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	if resp1.StatusCode != http.StatusOK || string(body1) != "line one\n" {
		t.Fatalf("initial log status=%d body=%q", resp1.StatusCode, string(body1))
	}
	offset1 := resp1.Header.Get("X-WGSE-Log-Offset")
	if offset1 != "9" || resp1.Header.Get("Accept-Ranges") != "bytes" {
		t.Fatalf("initial headers offset=%q accept-ranges=%q", offset1, resp1.Header.Get("Accept-Ranges"))
	}

	// Unchanged offset -> 416 with Content-Range: bytes */9
	req2, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req2.Header.Set(auth.APITokenHeader, testDesktopToken)
	req2.Header.Set("Range", "bytes=9-")
	resp2, err := ts.Client().Do(req2)
	if err != nil {
		t.Fatalf("GET unchanged range: %v", err)
	}
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusRequestedRangeNotSatisfiable || resp2.Header.Get("Content-Range") != "bytes */9" {
		t.Fatalf("unchanged range status=%d content-range=%q", resp2.StatusCode, resp2.Header.Get("Content-Range"))
	}

	// Append new bytes -> 206 Partial Content with only the delta
	f, err := os.OpenFile(logPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatalf("OpenFile: %v", err)
	}
	if _, err := f.WriteString("line two\r\n"); err != nil {
		f.Close()
		t.Fatalf("append: %v", err)
	}
	f.Close()

	gen1 := resp1.Header.Get("X-WGSE-Log-Generation")
	if gen1 == "" {
		t.Fatalf("missing X-WGSE-Log-Generation on initial log")
	}

	req3, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req3.Header.Set(auth.APITokenHeader, testDesktopToken)
	req3.Header.Set("Range", "bytes=9-")
	req3.Header.Set("X-WGSE-Log-Generation", gen1)
	resp3, err := ts.Client().Do(req3)
	if err != nil {
		t.Fatalf("GET delta range: %v", err)
	}
	body3, _ := io.ReadAll(resp3.Body)
	resp3.Body.Close()
	if resp3.StatusCode != http.StatusPartialContent || string(body3) != "line two\n" {
		t.Fatalf("delta range status=%d body=%q", resp3.StatusCode, string(body3))
	}
	if resp3.Header.Get("X-WGSE-Log-Offset") != "19" || resp3.Header.Get("Content-Range") != "bytes 9-18/19" {
		t.Fatalf("delta headers offset=%q content-range=%q", resp3.Header.Get("X-WGSE-Log-Offset"), resp3.Header.Get("Content-Range"))
	}

	// Append advances the cursor-bound X-WGSE-Log-Generation token.
	gen3 := resp3.Header.Get("X-WGSE-Log-Generation")
	if gen3 == "" || gen3 == gen1 {
		t.Fatalf("expected advanced cursor-bound generation across append: initial=%q delta=%q", gen1, gen3)
	}

	// Equal-size replacement (19 bytes) via atomic rename MUST reset cleanly to 200 OK with new X-WGSE-Log-Generation.
	equalTmp := filepath.Join(stateDir, "jobs", jobID+".equal.tmp")
	if err := os.WriteFile(equalTmp, []byte("rotated-equal-size\n"), 0o600); err != nil {
		t.Fatalf("WriteFile equalTmp: %v", err)
	}
	if err := os.Rename(equalTmp, logPath); err != nil {
		t.Fatalf("Rename equalTmp: %v", err)
	}
	req4, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req4.Header.Set(auth.APITokenHeader, testDesktopToken)
	req4.Header.Set("Range", "bytes=19-")
	req4.Header.Set("X-WGSE-Log-Generation", gen3)
	resp4, err := ts.Client().Do(req4)
	if err != nil {
		t.Fatalf("GET equal rotated range: %v", err)
	}
	body4, _ := io.ReadAll(resp4.Body)
	resp4.Body.Close()
	gen4 := resp4.Header.Get("X-WGSE-Log-Generation")
	if resp4.StatusCode != http.StatusOK || string(body4) != "rotated-equal-size\n" || gen4 == "" || gen4 == gen3 {
		t.Fatalf("equal rotation status=%d body=%q gen=%q (old=%q)", resp4.StatusCode, string(body4), gen4, gen3)
	}

	// Larger replacement (34 bytes > previous offset 19) via in-place overwrite, tested with ?since_generation=.
	if err := os.WriteFile(logPath, []byte("much-larger-rotated-log-contents!\n"), 0o600); err != nil {
		t.Fatalf("WriteFile larger: %v", err)
	}
	req5, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log?since_generation="+gen4, nil)
	req5.Header.Set(auth.APITokenHeader, testDesktopToken)
	req5.Header.Set("Range", "bytes=19-")
	resp5, err := ts.Client().Do(req5)
	if err != nil {
		t.Fatalf("GET larger rotated range: %v", err)
	}
	body5, _ := io.ReadAll(resp5.Body)
	resp5.Body.Close()
	gen5 := resp5.Header.Get("X-WGSE-Log-Generation")
	if resp5.StatusCode != http.StatusOK || string(body5) != "much-larger-rotated-log-contents!\n" || gen5 == "" || gen5 == gen4 {
		t.Fatalf("larger rotation status=%d body=%q gen=%q (old=%q)", resp5.StatusCode, string(body5), gen5, gen4)
	}
}

func TestNativeNextLogIncrementalActiveSplitWrites(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	startedCh := make(chan struct{}, 1)
	releaseCh := make(chan struct{})
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:    stateDir,
		MaxJobs:     1,
		CancelGrace: time.Second,
		Spawner: &serverFakeSpawner{
			handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
					select {
					case startedCh <- struct{}{}:
					default:
					}
					<-releaseCh
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				})
			},
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() {
		close(releaseCh)
		_ = mgr.Close(context.Background())
	}()

	srv, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	snap, err := mgr.Submit(jobs.SubmitRequest{Op: "qc/coverage"})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	jobID := snap.ID()
	<-startedCh

	logPath := filepath.Join(stateDir, "jobs", jobID+".log")
	// Write partial line "hel" + first byte of 'é' (0xC3).
	if err := os.WriteFile(logPath, []byte{'h', 'e', 'l', 0xC3}, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	req1, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req1.Header.Set(auth.APITokenHeader, testDesktopToken)
	resp1, err := ts.Client().Do(req1)
	if err != nil {
		t.Fatal(err)
	}
	body1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	gen := resp1.Header.Get("X-WGSE-Log-Generation")
	if resp1.StatusCode != http.StatusOK || string(body1) != "hel" || resp1.Header.Get("X-WGSE-Log-Offset") != "3" || gen == "" {
		t.Fatalf("split 1 status=%d body=%q offset=%q gen=%q", resp1.StatusCode, string(body1), resp1.Header.Get("X-WGSE-Log-Offset"), gen)
	}

	// Append second byte of 'é' (0xA9) + "lo\r" (trailing CR held back while active).
	f, err := os.OpenFile(logPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte{0xA9, 'l', 'o', '\r'}); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	req2, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req2.Header.Set(auth.APITokenHeader, testDesktopToken)
	req2.Header.Set("Range", "bytes=3-")
	req2.Header.Set("X-WGSE-Log-Generation", gen)
	resp2, err := ts.Client().Do(req2)
	if err != nil {
		t.Fatal(err)
	}
	body2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()
	gen2 := resp2.Header.Get("X-WGSE-Log-Generation")
	if resp2.StatusCode != http.StatusPartialContent || string(body2) != "élo" || resp2.Header.Get("X-WGSE-Log-Offset") != "7" || gen2 == "" || gen2 == gen {
		t.Fatalf("split 2 status=%d body=%q offset=%q gen=%q", resp2.StatusCode, string(body2), resp2.Header.Get("X-WGSE-Log-Offset"), gen2)
	}

	// Append "\nnext\n" -> completes held-back CR as single LF.
	f, err = os.OpenFile(logPath, os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.WriteString("\nnext\n"); err != nil {
		f.Close()
		t.Fatal(err)
	}
	f.Close()

	req3, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
	req3.Header.Set(auth.APITokenHeader, testDesktopToken)
	req3.Header.Set("Range", "bytes=7-")
	req3.Header.Set("X-WGSE-Log-Generation", gen2)
	resp3, err := ts.Client().Do(req3)
	if err != nil {
		t.Fatal(err)
	}
	body3, _ := io.ReadAll(resp3.Body)
	resp3.Body.Close()
	if resp3.StatusCode != http.StatusPartialContent || string(body3) != "\nnext\n" || resp3.Header.Get("X-WGSE-Log-Offset") != "14" {
		t.Fatalf("split 3 status=%d body=%q offset=%q", resp3.StatusCode, string(body3), resp3.Header.Get("X-WGSE-Log-Offset"))
	}
	if combined := string(body1) + string(body2) + string(body3); combined != "helélo\nnext\n" {
		t.Fatalf("combined active split log = %q, want %q", combined, "helélo\nnext\n")
	}
}

func TestNativeNextLogSameInodeSamePrefixOverwriteAndAppend(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:    stateDir,
		MaxJobs:     1,
		CancelGrace: time.Second,
		Spawner: &serverFakeSpawner{
			handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				})
			},
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	snap, err := mgr.Submit(jobs.SubmitRequest{Op: "qc/coverage"})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	jobID := snap.ID()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if got, gerr := mgr.Get(jobID); gerr == nil && got.Done() {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	logPath := filepath.Join(stateDir, "jobs", jobID+".log")
	statIno := func() uint64 {
		t.Helper()
		f, err := os.Open(logPath)
		if err != nil {
			t.Fatal(err)
		}
		defer f.Close()
		meta, err := confined.FileHandleMeta(f)
		if err != nil {
			t.Fatal(err)
		}
		return meta.Ino
	}

	doRange := func(offset int, gen string, useIfRange bool) (*http.Response, string) {
		t.Helper()
		req, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
		req.Header.Set(auth.APITokenHeader, testDesktopToken)
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", offset))
		if useIfRange {
			req.Header.Set("If-Range", gen)
		} else {
			req.Header.Set("X-WGSE-Log-Generation", gen)
		}
		resp, err := ts.Client().Do(req)
		if err != nil {
			t.Fatalf("range request failed: %v", err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp, string(body)
	}

	cases := []struct {
		name   string
		prefix string
	}{
		{name: "short_prefix", prefix: "header\n"},
		{name: "full_256B_prefix", prefix: strings.Repeat("H", 256) + "\n"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			initial := tc.prefix + "old\n"
			if err := os.WriteFile(logPath, []byte(initial), 0o600); err != nil {
				t.Fatalf("WriteFile initial: %v", err)
			}
			origIno := statIno()

			// Initial preview -> 200 OK.
			req1, _ := http.NewRequest(http.MethodGet, ts.URL+"/api/next/jobs/"+jobID+"/log", nil)
			req1.Header.Set(auth.APITokenHeader, testDesktopToken)
			resp1, err := ts.Client().Do(req1)
			if err != nil {
				t.Fatalf("initial GET: %v", err)
			}
			body1, _ := io.ReadAll(resp1.Body)
			resp1.Body.Close()
			gen1 := resp1.Header.Get("X-WGSE-Log-Generation")
			if resp1.StatusCode != http.StatusOK || string(body1) != initial || resp1.Header.Get("X-WGSE-Log-Offset") != fmt.Sprintf("%d", len(initial)) || gen1 == "" {
				t.Fatalf("initial status=%d body=%q offset=%q gen=%q", resp1.StatusCode, string(body1), resp1.Header.Get("X-WGSE-Log-Offset"), gen1)
			}

			// Unchanged -> 416 with identical X-WGSE-Log-Generation.
			respUnchanged, _ := doRange(len(initial), gen1, false)
			if respUnchanged.StatusCode != http.StatusRequestedRangeNotSatisfiable || respUnchanged.Header.Get("X-WGSE-Log-Generation") != gen1 {
				t.Fatalf("unchanged status=%d gen=%q want 416 gen=%q", respUnchanged.StatusCode, respUnchanged.Header.Get("X-WGSE-Log-Generation"), gen1)
			}

			// 1. Same-inode, same-prefix, equal-size in-place overwrite ("...old\n" -> "...new\n") -> 200 OK reset!
			equalContent := tc.prefix + "new\n"
			if err := os.WriteFile(logPath, []byte(equalContent), 0o600); err != nil {
				t.Fatalf("WriteFile equal: %v", err)
			}
			if gotIno := statIno(); gotIno != origIno {
				t.Fatalf("expected same inode on equal overwrite: got %d want %d", gotIno, origIno)
			}
			respEqual, bodyEqual := doRange(len(initial), gen1, false)
			genEqual := respEqual.Header.Get("X-WGSE-Log-Generation")
			if respEqual.StatusCode != http.StatusOK || bodyEqual != equalContent || respEqual.Header.Get("X-WGSE-Log-Offset") != fmt.Sprintf("%d", len(equalContent)) || genEqual == "" || genEqual == gen1 {
				t.Fatalf("equal overwrite status=%d body=%q offset=%q gen=%q (old=%q)", respEqual.StatusCode, bodyEqual, respEqual.Header.Get("X-WGSE-Log-Offset"), genEqual, gen1)
			}

			// 2. Same-inode, same-prefix, larger in-place overwrite ("...new\n" -> "...new-longer-line\n") -> 200 OK reset!
			largerContent := tc.prefix + "new-longer-line\n"
			if err := os.WriteFile(logPath, []byte(largerContent), 0o600); err != nil {
				t.Fatalf("WriteFile larger: %v", err)
			}
			if gotIno := statIno(); gotIno != origIno {
				t.Fatalf("expected same inode on larger overwrite: got %d want %d", gotIno, origIno)
			}
			respLarger, bodyLarger := doRange(len(equalContent), genEqual, true)
			genLarger := respLarger.Header.Get("X-WGSE-Log-Generation")
			if respLarger.StatusCode != http.StatusOK || bodyLarger != largerContent || respLarger.Header.Get("X-WGSE-Log-Offset") != fmt.Sprintf("%d", len(largerContent)) || genLarger == "" || genLarger == genEqual {
				t.Fatalf("larger overwrite status=%d body=%q offset=%q gen=%q (old=%q)", respLarger.StatusCode, bodyLarger, respLarger.Header.Get("X-WGSE-Log-Offset"), genLarger, genEqual)
			}

			// 3. Normal append ("...new-longer-line\n" -> "...new-longer-line\nmore\n") -> 206 incremental delta!
			f, err := os.OpenFile(logPath, os.O_WRONLY|os.O_APPEND, 0o600)
			if err != nil {
				t.Fatalf("OpenFile append: %v", err)
			}
			if _, err := f.WriteString("more\n"); err != nil {
				f.Close()
				t.Fatalf("WriteString append: %v", err)
			}
			f.Close()

			respAppend, bodyAppend := doRange(len(largerContent), genLarger, false)
			genAppend := respAppend.Header.Get("X-WGSE-Log-Generation")
			wantTotal := len(largerContent) + len("more\n")
			wantRange := fmt.Sprintf("bytes %d-%d/%d", len(largerContent), wantTotal-1, wantTotal)
			if respAppend.StatusCode != http.StatusPartialContent || bodyAppend != "more\n" || respAppend.Header.Get("X-WGSE-Log-Offset") != fmt.Sprintf("%d", wantTotal) || respAppend.Header.Get("Content-Range") != wantRange || genAppend == "" || genAppend == genLarger {
				t.Fatalf("normal append status=%d body=%q offset=%q range=%q gen=%q (old=%q)", respAppend.StatusCode, bodyAppend, respAppend.Header.Get("X-WGSE-Log-Offset"), respAppend.Header.Get("Content-Range"), genAppend, genLarger)
			}

			// Unchanged poll after append -> 416 with matching advanced generation.
			respAfter, _ := doRange(wantTotal, genAppend, false)
			if respAfter.StatusCode != http.StatusRequestedRangeNotSatisfiable || respAfter.Header.Get("X-WGSE-Log-Generation") != genAppend || respAfter.Header.Get("Content-Range") != fmt.Sprintf("bytes */%d", wantTotal) {
				t.Fatalf("unchanged after append status=%d range=%q gen=%q (want %q)", respAfter.StatusCode, respAfter.Header.Get("Content-Range"), respAfter.Header.Get("X-WGSE-Log-Generation"), genAppend)
			}
		})
	}
}

func TestNativeJobsListETagAndPagination(t *testing.T) {
	t.Parallel()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{
		StateDir:    t.TempDir(),
		MaxJobs:     1,
		CancelGrace: time.Second,
		Spawner: &serverFakeSpawner{
			handler: func(spec jobs.WorkerLaunchSpec) jobs.WorkerProcess {
				return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0
				})
			},
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	srv, err := New(Config{APIToken: testDesktopToken, NativeJobManager: mgr})
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	defer srv.Close()
	ts, _ := startDesktopTestServer(t, srv)

	s1, err := mgr.Submit(jobs.SubmitRequest{Op: "qc/coverage"})
	if err != nil {
		t.Fatalf("Submit 1: %v", err)
	}
	s2, err := mgr.Submit(jobs.SubmitRequest{Op: "lineage/y"})
	if err != nil {
		t.Fatalf("Submit 2: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		g1, e1 := mgr.Get(s1.ID())
		g2, e2 := mgr.Get(s2.ID())
		if e1 == nil && e2 == nil && g1.Done() && g2.Done() {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}

	for _, endpoint := range []string{"/api/next/jobs?detail=1", "/v1/jobs?detail=1"} {
		req1, _ := http.NewRequest(http.MethodGet, ts.URL+endpoint, nil)
		req1.Header.Set(auth.APITokenHeader, testDesktopToken)
		resp1, err := ts.Client().Do(req1)
		if err != nil {
			t.Fatalf("GET %s: %v", endpoint, err)
		}
		resp1.Body.Close()
		etag := resp1.Header.Get("ETag")
		if resp1.StatusCode != http.StatusOK || etag == "" {
			t.Fatalf("GET %s status=%d etag=%q", endpoint, resp1.StatusCode, etag)
		}

		req2, _ := http.NewRequest(http.MethodGet, ts.URL+endpoint, nil)
		req2.Header.Set(auth.APITokenHeader, testDesktopToken)
		req2.Header.Set("If-None-Match", etag)
		resp2, err := ts.Client().Do(req2)
		if err != nil {
			t.Fatalf("conditional GET %s: %v", endpoint, err)
		}
		body2, _ := io.ReadAll(resp2.Body)
		resp2.Body.Close()
		if resp2.StatusCode != http.StatusNotModified || len(body2) != 0 {
			t.Fatalf("conditional GET %s status=%d len=%d", endpoint, resp2.StatusCode, len(body2))
		}
	}

	// Pagination returns 1 item and marks complete=false when more exist.
	respPage, pageBody := doJSON(t, ts.Client(), http.MethodGet, ts.URL+"/api/next/jobs?limit=1&offset=0", nil, map[string]string{
		auth.APITokenHeader: testDesktopToken,
	})
	if respPage.StatusCode != http.StatusOK {
		t.Fatalf("paged status=%d", respPage.StatusCode)
	}
	listed, _ := pageBody["jobs"].([]any)
	if len(listed) != 1 || pageBody["complete"] != false {
		t.Fatalf("paged jobs len=%d complete=%v, want 1 and false", len(listed), pageBody["complete"])
	}
}

type truncateLogOnHeader struct {
	*httptest.ResponseRecorder
	path string
	t    *testing.T
}

func (w truncateLogOnHeader) WriteHeader(code int) {
	w.ResponseRecorder.WriteHeader(code)
	if err := os.Truncate(w.path, 0); err != nil {
		w.t.Fatal(err)
	}
}

func TestNativeNextLogAbortsTruncatedSnapshot(t *testing.T) {
	stateDir := t.TempDir()
	mgr, err := jobs.NewManager(testManagerOptions(t, jobs.ManagerOptions{StateDir: stateDir, Spawner: &serverFakeSpawner{handler: func(jobs.WorkerLaunchSpec) jobs.WorkerProcess {
		return newServerFakeWorker(func(_ jobs.WorkerRequest, _ io.Reader, stdout io.Writer, _ <-chan struct{}) int {
			fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
			return 0
		})
	}}}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	snap, err := mgr.Submit(jobs.SubmitRequest{Op: "qc/coverage"})
	if err != nil {
		t.Fatal(err)
	}
	for deadline := time.Now().Add(3 * time.Second); ; {
		got, err := mgr.Get(snap.ID())
		if err != nil {
			t.Fatal(err)
		}
		if got.Done() {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("job did not finish")
		}
		time.Sleep(time.Millisecond)
	}
	path := filepath.Join(stateDir, "jobs", snap.ID()+".log")
	for _, query := range []string{"", "bytes=0-", "v1", "download"} {
		t.Run(query, func(t *testing.T) {
			if err := os.WriteFile(path, []byte("complete log\n"), 0600); err != nil {
				t.Fatal(err)
			}
			w := truncateLogOnHeader{httptest.NewRecorder(), path, t}
			defer func() {
				if got := recover(); got != http.ErrAbortHandler {
					t.Errorf("got panic %v, want stream abort", got)
				}
			}()
			r := httptest.NewRequest("GET", "/log", nil)
			r.Header.Set("Range", query)
			switch query {
			case "v1":
				(&Server{}).serveNativeV1JobLog(w, r, mgr, snap.ID())
			case "download":
				(&Server{}).streamNativeFullLogDownload(w, mgr, snap.ID())
			default:
				(&Server{}).serveNativeNextLogPreview(w, r, workspaceSnapshot{}, mgr, snap.ID())
			}
		})
	}
}
