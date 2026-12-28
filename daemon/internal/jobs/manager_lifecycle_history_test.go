package jobs

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

type funcSpawner func(spec WorkerLaunchSpec) WorkerProcess

func (f funcSpawner) Spawn(_ context.Context, spec WorkerLaunchSpec) (WorkerProcess, error) {
	return f(spec), nil
}

func TestCloseRetriesUnsavedTerminalRecords(t *testing.T) {
	t.Parallel()
	for _, failure := range []string{"transient", "persistent"} {
		t.Run(failure, func(t *testing.T) {
			mgr, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: t.TempDir()}))
			if err != nil {
				t.Fatal(err)
			}
			defer mgr.Close(context.Background())
			rec := &JobRecord{
				Schema: RecordSchema, ID: "20261212-100000-r00001", Kind: KindJob,
				Op: "bam/verify-conversion", Status: StatusSucceeded, Created: JobTimestamp(time.Now()),
			}
			path := filepath.Join(mgr.jobsDir, rec.ID+".json")
			if err := os.Mkdir(path, 0o700); err != nil {
				t.Fatal(err)
			}
			mgr.mu.Lock()
			mgr.setUnsavedLocked(rec)
			mgr.mu.Unlock()
			mgr.persistFinished(rec)
			if failure == "transient" {
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			}
			err = mgr.Close(context.Background())
			if failure == "persistent" {
				if err == nil {
					t.Fatal("Close reported success while the terminal record was still unwritable")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			got, err := ReadRecord(path)
			if err != nil || got.Status != StatusSucceeded {
				t.Fatalf("terminal record not saved at shutdown: got %v, error %v", got, err)
			}
		})
	}
}

// TestHelperOwnerGuardHolder holds owner.guard in a separate OS process for cross-process lock tests.
func TestHelperOwnerGuardHolder(t *testing.T) {
	dir := os.Getenv("WGSE_TEST_OWNER_LOCK_DIR")
	if dir == "" {
		return
	}
	lock, err := acquireOwnerLock(dir)
	if err != nil {
		fmt.Fprintf(os.Stderr, "acquireOwnerLock failed: %v\n", err)
		os.Exit(2)
	}
	fmt.Fprintln(os.Stdout, "LOCKED")
	// Stay alive until stdin closes or killed.
	_, _ = io.ReadAll(os.Stdin)
	lock.Release()
	os.Exit(0)
}

// TestHelperStderrFlushWorker writes final stderr diagnostics immediately before exiting.
func TestHelperStderrFlushWorker(t *testing.T) {
	if os.Getenv("WGSE_TEST_STDERR_FLUSH_MODE") != "1" {
		return
	}
	br := bufio.NewReader(os.Stdin)
	_, _ = br.ReadString('\n')
	fmt.Fprintln(os.Stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
	for i := 0; i < 16; i++ {
		fmt.Fprintf(os.Stderr, "final-stderr-diagnostic-line-%02d\n", i)
	}
	os.Exit(0)
}

func TestRemoteDirectoryOutputNames(t *testing.T) {
	t.Parallel()
	for path, want := range map[string]string{
		`C:\private\reports\`:  "reports",
		`C:\private/reports\/`: "reports",
		`/private/reports//`:   "reports",
		`C:\`:                  "",
		`/`:                    "",
	} {
		outputs := redactRemoteOutputs([]any{map[string]any{"path": path}})
		if got := outputs[0].(map[string]any)["name"]; got != want {
			t.Errorf("remote name for %q = %q, want %q", path, got, want)
		}
	}
}

// P0 #1: Explicit remote field allowlist across RemoteDetail, View(RedactRemote), and SSE frames.
func TestRemoteAllowlistRedactsPathsAndWorkerText(t *testing.T) {
	t.Parallel()
	secrets := []string{
		"/data/private/secret_genome.bam",
		"/data/private/secret_dest.cram",
		"/data/private/repair_target.fa",
		"/data/private/resource_ref.fa",
		"/data/private/artifact_source.vcf",
		"/data/private/ref_library",
		"/data/private/manifest.json",
		"Alice Secret Person",
	}

	code := "input_unavailable"
	rec := &JobRecord{
		Schema:  RecordSchema,
		ID:      "20261212-100000-r00001",
		Op:      "bam/verify-conversion",
		Kind:    KindJob,
		Params:  map[string]any{"input": secrets[0], "outdir": "/data/private"},
		Status:  StatusFailed,
		Created: "2026-12-12T10:00:00+00:00",
		Origin:  &JobOrigin{Surface: "person", People: []string{secrets[7]}},
		Progress: &JobProgress{
			Stage:         "verify",
			Step:          "compare",
			StepStatus:    "running",
			Message:       "Verifying destination " + secrets[1],
			Fraction:      ptrFloat(0.5),
			FractionScope: "job",
		},
		Error: &JobError{
			Kind:     "failure",
			Code:     &code,
			Message:  "Could not read input " + secrets[0],
			RepairOp: "ref/index",
			Repair: &RepairHint{
				Op:     "ref/index",
				Path:   secrets[2],
				Params: map[string]any{"fasta": secrets[2]},
			},
		},
		ReferenceIdentity: &ReferenceDownload{Code: "hs38", Library: secrets[5]},
		Result: map[string]any{
			"status":    "error",
			"exit_code": float64(1),
			"op":        "bam/verify-conversion",
			"manifest":  secrets[6],
			"inputs":    []any{map[string]any{"path": secrets[0]}},
			"resources": []any{map[string]any{"role": "reference", "path": secrets[3]}},
			"details":   map[string]any{"conversion": map[string]any{"destination": secrets[1]}},
			"outputs": []any{
				map[string]any{
					"path":           "/data/private/report.json",
					"canonical_path": "/data/private/report.json",
					"index":          "/data/private/report.json.idx",
					"role":           "report_json",
					"exists":         true,
					"size_bytes":     float64(1024),
					"artifact": map[string]any{
						"retained": true,
						"sources":  []any{map[string]any{"path": secrets[4]}},
					},
				},
			},
			"warnings": []any{
				map[string]any{"kind": "warning", "code": "ref_warn", "message": "Problem at " + secrets[3]},
			},
			"error": map[string]any{
				"kind":      "failure",
				"code":      code,
				"message":   "Failed on " + secrets[0],
				"repair_op": "ref/index",
				"repair":    map[string]any{"op": "ref/index", "path": secrets[2]},
			},
		},
	}

	assertNoSecrets := func(label string, raw []byte) {
		t.Helper()
		s := string(raw)
		for _, sec := range secrets {
			if strings.Contains(s, sec) {
				t.Fatalf("%s leaked secret %q in payload: %s", label, sec, s)
			}
		}
	}

	// 1. RemoteDetail
	rdJSON, err := json.Marshal(rec.RemoteDetail(nil))
	if err != nil {
		t.Fatal(err)
	}
	assertNoSecrets("RemoteDetail", rdJSON)

	// 2. View(RedactRemote: true)
	rv := NewJobSnapshot(rec, nil).View(ViewOptions{Full: true, IncludeInvocation: true, IncludeInputs: true, RedactRemote: true})
	rvJSON, err := json.Marshal(rv)
	if err != nil {
		t.Fatal(err)
	}
	assertNoSecrets("RemoteView", rvJSON)
	if rv.Error == nil || rv.Error.Code == nil || *rv.Error.Code != code || rv.Error.Message != "" || rv.Error.Repair != nil {
		t.Fatalf("unexpected remote error projection: %+v", rv.Error)
	}
	if rv.Progress == nil || rv.Progress.Stage != "verify" || rv.Progress.Message != "" {
		t.Fatalf("unexpected remote progress projection: %+v", rv.Progress)
	}
	outs, _ := rv.Result["outputs"].([]any)
	if len(outs) != 1 {
		t.Fatalf("expected 1 remote output, got %v", rv.Result["outputs"])
	}
	o0 := outs[0].(map[string]any)
	if o0["name"] != "report.json" {
		t.Fatalf("expected output basename report.json, got %v", o0["name"])
	}
	art, _ := o0["artifact"].(map[string]any)
	if art["retained"] != true || art["sources"] != nil {
		t.Fatalf("remote artifact must retain only 'retained', got %v", art)
	}

	// 3. Per-job and global SSE with RedactRemote: true (both replay and live).
	hub := NewEventHub(EventHubOptions{})
	defer hub.Close()
	hub.Publish(rec.ID, rec.Op, ProgressEvent(0, "2026-12-12T10:00:01+00:00", rec.Progress), nil)

	jobSub := hub.SubscribeJob(rec.ID, 0, nil)
	globalSub := hub.SubscribeGlobal([]GlobalJobEvent{{
		JobID:    rec.ID,
		Op:       rec.Op,
		Type:     "status",
		Time:     "2026-12-12T10:00:01+00:00",
		Status:   StatusRunning,
		Progress: rec.Progress.Clone(),
		Error:    rec.Error.Clone(),
	}})

	// Publish live progress and terminal error frames after subscribe.
	hub.Publish(rec.ID, rec.Op, ProgressEvent(0, "2026-12-12T10:00:02+00:00", rec.Progress), nil)
	hub.Publish(rec.ID, rec.Op, JobEvent{Type: "status", Time: "2026-12-12T10:00:03+00:00", Status: StatusFailed}, rec.Error)

	rec1 := httptest.NewRecorder()
	_ = WriteJobSSE(context.Background(), rec1, jobSub, SSEOptions{RedactRemote: true})
	assertNoSecrets("RemoteJobSSE", rec1.Body.Bytes())
	if !strings.Contains(rec1.Body.String(), `"stage":"verify"`) {
		t.Fatalf("RemoteJobSSE missing stage field: %s", rec1.Body.String())
	}

	// Closing the hub leaves the replay available and closes the live stream.
	hub.Close()
	rec2 := httptest.NewRecorder()
	_ = WriteGlobalSSE(context.Background(), rec2, globalSub, SSEOptions{RedactRemote: true})
	assertNoSecrets("RemoteGlobalSSE", rec2.Body.Bytes())
	if !strings.Contains(rec2.Body.String(), `"code":"input_unavailable"`) {
		t.Fatalf("RemoteGlobalSSE missing safe error code: %s", rec2.Body.String())
	}
}

// P0 #2: Preserve nil vs non-nil empty []string{} vs populated Allowed in worker JSONL request.
func TestWorkerRequestAllowedNilEmptyPopulated(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name     string
		allowed  []string
		wantFrag string
	}{
		{name: "nil_unrestricted", allowed: nil, wantFrag: `"allowed":null`},
		{name: "empty_deny_all", allowed: []string{}, wantFrag: `"allowed":[]`},
		{name: "populated", allowed: []string{"/safe/folder"}, wantFrag: `"allowed":["/safe/folder"]`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := make(chan string, 1)
			spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
				rawLine, err := spec.Request.MarshalLine()
				if err != nil {
					t.Errorf("MarshalLine: %v", err)
				}
				captured <- string(rawLine)
				return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0, ""
				})
			})
			mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
				StateDir: t.TempDir(),
				Allowed:  tc.allowed,
				Spawner:  spawner,
			}))
			if err != nil {
				t.Fatalf("NewManager: %v", err)
			}
			defer mgr.Close(context.Background())

			snap, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
			if err != nil {
				t.Fatalf("Submit: %v", err)
			}
			_, _ = mgr.Wait(context.Background(), snap.ID(), 5*time.Second)

			line := <-captured
			if !strings.Contains(line, tc.wantFrag) {
				t.Fatalf("worker JSONL request = %s, want fragment %s", line, tc.wantFrag)
			}
		})
	}
}

// P0 #3: Persistent owner.guard kernel lock excludes concurrent processes and survives release.
func TestOwnerGuardKernelLockExclusion(t *testing.T) {
	t.Parallel()
	jobsDir := filepath.Join(t.TempDir(), "jobs")

	mgr1, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatalf("first NewManager: %v", err)
	}
	guardPath := filepath.Join(jobsDir, "owner.guard")
	if _, err := os.Stat(guardPath); err != nil {
		t.Fatalf("expected owner.guard to exist: %v", err)
	}
	// Same-process exclusion.
	if _, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir})); err == nil {
		t.Fatalf("expected second NewManager in same process to fail while owner.guard is held")
	}
	if err := mgr1.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}
	// owner.guard inode MUST remain on disk (never unlinked).
	if _, err := os.Stat(guardPath); err != nil {
		t.Fatalf("expected owner.guard inode to persist after Close: %v", err)
	}

	// Cross-process exclusion: spawn child holding owner.guard.
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(exe, "-test.run=^TestHelperOwnerGuardHolder$")
	cmd.Env = append(os.Environ(), "WGSE_TEST_OWNER_LOCK_DIR="+jobsDir)
	stdinPipe, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	reap := sync.OnceFunc(func() { _ = stdinPipe.Close(); _ = cmd.Process.Kill(); _ = cmd.Wait() })
	defer reap()
	readyCh := make(chan struct {
		line string
		err  error
	}, 1)
	go func() {
		line, err := bufio.NewReader(stdoutPipe).ReadString('\n')
		readyCh <- struct {
			line string
			err  error
		}{line, err}
	}()
	select {
	case ready := <-readyCh:
		if ready.err != nil || strings.TrimSpace(ready.line) != "LOCKED" {
			t.Fatalf("helper failed to acquire owner.guard: ready=%q err=%v", ready.line, ready.err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for owner.guard helper")
	}

	// While child process holds owner.guard, NewManager must be rejected.
	if _, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir})); err == nil {
		_ = cmd.Process.Kill()
		t.Fatalf("expected NewManager to fail while another process holds owner.guard")
	}

	// Kill child abruptly (simulate crash) -> kernel immediately releases lock -> NewManager succeeds!
	reap()

	mgr2, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatalf("NewManager after crashed holder exited: %v", err)
	}
	_ = mgr2.Close(context.Background())
}

// P1 #4: Cancellation grace timer starts independently of stalled stdin write and stdout drains concurrently.
func TestCancelStalledLargeRequestDoesNotBlockGraceTimer(t *testing.T) {
	t.Parallel()
	stalled := &stalledStdinWorker{
		termCh: make(chan struct{}),
		doneCh: make(chan struct{}),
	}
	stalled.inR, stalled.inW = io.Pipe()
	stalled.outR, stalled.outW = io.Pipe()

	spawned := make(chan struct{})
	spawner := funcSpawner(func(_ WorkerLaunchSpec) WorkerProcess {
		close(spawned)
		return stalled
	})

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:    t.TempDir(),
		CancelGrace: 100 * time.Millisecond,
		KillGrace:   100 * time.Millisecond,
		Spawner:     spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	// Submit a large request (> 128 KiB) to a worker that never reads stdin.
	bigVal := strings.Repeat("A", 160*1024)
	snap, err := mgr.Submit(SubmitRequest{
		Op:     "call/small",
		Kind:   KindJob,
		Params: map[string]any{"blob": bigVal},
	})
	if err != nil {
		t.Fatal(err)
	}
	<-spawned

	// Emit a stdout progress event BEFORE stdin is consumed to prove stdout drains concurrently.
	sub, err := mgr.SubscribeJob(snap.ID(), 0)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	go func() {
		_, _ = fmt.Fprintln(stalled.outW, `{"event":"progress","stage":"early","message":"before-stdin-read"}`)
	}()

	// Verify early progress arrives while Write(reqLine) is still blocked on stdin!
	sawEarly := false
	deadline := time.After(2 * time.Second)
	for !sawEarly {
		select {
		case ev := <-sub.Events():
			if ev.Type == "progress" && ev.Stage == "early" {
				sawEarly = true
			}
		case <-deadline:
			t.Fatalf("stdout did not drain concurrently while stdin write was blocked")
		}
	}

	// Cancel now: grace timer MUST fire ~100ms later and call Terminate without blocking on stdin!
	start := time.Now()
	if _, err := mgr.Cancel(snap.ID(), true); err != nil {
		t.Fatalf("Cancel: %v", err)
	}
	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 3*time.Second)
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	elapsed := time.Since(start)
	if finalSnap.Status() != StatusCancelled {
		t.Fatalf("status = %s, want cancelled", finalSnap.Status())
	}
	if !stalled.terminated.Load() {
		t.Fatalf("expected Terminate to be called after grace timer")
	}
	if elapsed > 2*time.Second {
		t.Fatalf("cancellation hung before grace timer fired: elapsed=%v", elapsed)
	}
}

type stalledStdinWorker struct {
	inR        *io.PipeReader
	inW        *io.PipeWriter
	outR       *io.PipeReader
	outW       *io.PipeWriter
	termCh     chan struct{}
	doneCh     chan struct{}
	terminated atomic.Bool
	closeOnce  sync.Once
}

func (w *stalledStdinWorker) PID() int              { return 77777 }
func (w *stalledStdinWorker) Stdin() io.WriteCloser { return w.inW }
func (w *stalledStdinWorker) Stdout() io.ReadCloser { return w.outR }
func (w *stalledStdinWorker) Wait() (int, string, error) {
	<-w.doneCh
	return 137, "SIGKILL", nil
}
func (w *stalledStdinWorker) Terminate(_ context.Context, _ time.Duration) error {
	w.terminated.Store(true)
	w.closeOnce.Do(func() {
		_ = w.inR.Close()
		_ = w.outW.Close()
		close(w.termCh)
		close(w.doneCh)
	})
	return nil
}

// P1 #5: Startup abort uses concurrent reaper (never deadlocks Terminate waiting for Wait)
// and ExecWorkerSpawner flushes final stderr diagnostics before closing the log.
func TestStartupAbortReapsChildAndFlushesStderr(t *testing.T) {
	t.Parallel()
	// Part A: Terminate waits until Wait() has actually been entered (simulating Linux zombie leader).
	waitEntered := make(chan struct{})
	releaseWait := make(chan struct{})
	inSpawn := make(chan struct{})
	resumeSpawn := make(chan struct{})

	reapOrderWorker := &reapDependentWorker{
		waitEntered: waitEntered,
		releaseWait: releaseWait,
	}
	reapOrderWorker.inR, reapOrderWorker.inW = io.Pipe()
	reapOrderWorker.outR, reapOrderWorker.outW = io.Pipe()

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:  t.TempDir(),
		KillGrace: 200 * time.Millisecond,
		Spawner: funcSpawner(func(_ WorkerLaunchSpec) WorkerProcess {
			close(inSpawn)
			<-resumeSpawn
			return reapOrderWorker
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob})
	if err != nil {
		t.Fatal(err)
	}
	<-inSpawn
	// Cancel while Spawn is still in flight -> startup abort path!
	if _, err := mgr.Cancel(snap.ID(), true); err != nil {
		t.Fatalf("Cancel during spawn: %v", err)
	}
	close(resumeSpawn)

	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 3*time.Second)
	if err != nil {
		t.Fatalf("Wait after startup abort: %v", err)
	}
	if finalSnap.Status() != StatusCancelled {
		t.Fatalf("startup abort status = %s, want cancelled", finalSnap.Status())
	}

	// Part B: ExecWorkerSpawner flushes all final stderr lines before log closes.
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	mgr2, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: t.TempDir(),
		Spawner: &ExecWorkerSpawner{
			Executable: exe,
			Args:       []string{"-test.run=^TestHelperStderrFlushWorker$"},
			Env:        append(os.Environ(), "WGSE_TEST_STDERR_FLUSH_MODE=1"),
		},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr2.Close(context.Background())

	snap2, err := mgr2.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
	if err != nil {
		t.Fatal(err)
	}
	final2, err := mgr2.Wait(context.Background(), snap2.ID(), 10*time.Second)
	if err != nil || final2.Status() != StatusSucceeded {
		t.Fatalf("stderr flush worker failed: snap=%v err=%v", final2, err)
	}
	logData, _, err := mgr2.ReadLog(snap2.ID(), 0, 0)
	if err != nil {
		t.Fatalf("ReadLog: %v", err)
	}
	if !strings.Contains(string(logData), "final-stderr-diagnostic-line-15") {
		t.Fatalf("final stderr diagnostics were dropped before log close: %q", string(logData))
	}
}

type reapDependentWorker struct {
	inR         *io.PipeReader
	inW         *io.PipeWriter
	outR        *io.PipeReader
	outW        *io.PipeWriter
	waitEntered chan struct{}
	releaseWait chan struct{}
	waitOnce    sync.Once
	termOnce    sync.Once
}

func (w *reapDependentWorker) PID() int              { return 88888 }
func (w *reapDependentWorker) Stdin() io.WriteCloser { return w.inW }
func (w *reapDependentWorker) Stdout() io.ReadCloser { return w.outR }
func (w *reapDependentWorker) Wait() (int, string, error) {
	w.waitOnce.Do(func() { close(w.waitEntered) })
	<-w.releaseWait
	return 137, "SIGKILL", nil
}
func (w *reapDependentWorker) Terminate(ctx context.Context, _ time.Duration) error {
	// Require Wait() to already be running concurrently (otherwise deadlock until ctx expires!).
	select {
	case <-w.waitEntered:
	case <-ctx.Done():
		return ctx.Err()
	}
	w.termOnce.Do(func() {
		_ = w.inR.Close()
		_ = w.outW.Close()
		close(w.releaseWait)
	})
	return nil
}

// P1 #7: History removal waits for terminal save and never resurrects removed records/logs.
func TestRemoveHistoryWaitsForTerminalSave(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	synctest.Test(t, func(t *testing.T) {
		const jobID = "00000000-0000-4000-8000-000000000001"
		saveEntered := make(chan struct{})
		releaseSave := make(chan struct{})
		var saveHeld atomic.Bool
		var releaseOnce sync.Once
		release := func() { releaseOnce.Do(func() { close(releaseSave) }) }
		mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
			StateDir: stateDir,
			Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
				return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0, ""
				})
			}),
		}))
		if err != nil {
			t.Fatal(err)
		}
		var removeDone chan struct{}
		defer func() {
			release()
			// Close joins the manager's worker, including its terminal persistence.
			if err := mgr.Close(context.Background()); err != nil {
				t.Errorf("Close: %v", err)
			}
			if removeDone != nil {
				<-removeDone
			}
		}()
		mgr.history.onBeforeSave = func(id string, status Status) {
			// Hold only the first terminal save: a synchronous retry must not
			// conceal a missing wait in RemoveHistory by blocking here too.
			if id == jobID && status.IsFinished() && saveHeld.CompareAndSwap(false, true) {
				close(saveEntered)
				<-releaseSave
			}
		}

		if _, err := mgr.Submit(SubmitRequest{ID: jobID, Op: "info/quick", Kind: KindQuery}); err != nil {
			t.Fatal(err)
		}
		<-saveEntered
		for _, ext := range []string{".json", ".log"} {
			if _, err := os.Stat(filepath.Join(mgr.JobsDir(), jobID+ext)); err != nil {
				t.Fatalf("before removal, %s%s: %v", jobID, ext, err)
			}
		}

		var removed []string
		var removeErr error
		probed := false
		mgr.onAfterHistoryRemove = func() {
			// Neither memory nor disk holds the old job now. Until its removal
			// event is published, only the reservation protects a new job's ID.
			probed = true
			request := SubmitRequest{ID: jobID, Op: "info/quick", Kind: KindQuery}
			checkReserved := func(name string, err error) {
				var conflict *RequestError
				if !errors.As(err, &conflict) || conflict.Code != "job_id_in_use" {
					t.Errorf("%s during removal: got %v, want job_id_in_use", name, err)
				}
			}
			checkReserved("availability check", mgr.CheckJobIDAvailable(jobID))
			_, singleErr := mgr.Submit(request)
			checkReserved("single submission", singleErr)
			_, batchErr := mgr.SubmitBatch([]SubmitRequest{request})
			checkReserved("batch submission", batchErr)
		}
		removeDone = make(chan struct{})
		go func() {
			defer close(removeDone)
			removed, removeErr = mgr.RemoveHistory([]string{jobID}, false, true)
		}()
		synctest.Wait()
		select {
		case <-removeDone:
			t.Fatalf("RemoveHistory returned before terminal Save was released: (%v, %v)", removed, removeErr)
		default:
		}

		release()
		<-removeDone
		// Removal may already have forgotten the job, so Manager.Wait cannot
		// join it here. Drain the worker before checking for late publication.
		mgr.wg.Wait()
		if removeErr != nil || len(removed) != 1 || removed[0] != jobID {
			t.Fatalf("RemoveHistory = (%v, %v), want [%s]", removed, removeErr, jobID)
		}
		if !probed || mgr.CheckJobIDAvailable(jobID) != nil {
			t.Fatal("expected the reserved ID to become available after removal")
		}
		assertAbsent := func(m *Manager) {
			t.Helper()
			_, err := m.Get(jobID)
			var reqErr *RequestError
			if !errors.As(err, &reqErr) || reqErr.Status != 404 || reqErr.Code != "unknown_job" {
				t.Errorf("Get removed job: %v, want unknown_job (404)", err)
			}
			for _, ext := range []string{".json", ".log"} {
				if _, err := os.Stat(filepath.Join(m.JobsDir(), jobID+ext)); !errors.Is(err, os.ErrNotExist) {
					t.Errorf("removed %s%s still exists: stat err=%v", jobID, ext, err)
				}
			}
		}
		assertAbsent(mgr)
		if err := mgr.Close(context.Background()); err != nil {
			t.Fatalf("Close after save: %v", err)
		}
		reopened, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: stateDir}))
		if err != nil {
			t.Fatalf("reopen: %v", err)
		}
		defer func() {
			if err := reopened.Close(context.Background()); err != nil {
				t.Errorf("Close reopened manager: %v", err)
			}
		}()
		assertAbsent(reopened)
	})
}

// P1 #8: Close refuses new mutations and waits for admitted mutations before releasing owner.guard.
func TestCloseWaitsForInFlightMutationsAndRefusesNewOnes(t *testing.T) {
	t.Parallel()
	jobsDir := filepath.Join(t.TempDir(), "jobs")
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir: jobsDir,
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}

	snap, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = mgr.Wait(context.Background(), snap.ID(), 5*time.Second)

	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	// Submit and RemoveHistory after Close MUST both fail with 503 stopping.
	if _, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery}); err == nil {
		t.Fatalf("expected Submit after Close to fail")
	} else {
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Status != 503 {
			t.Fatalf("expected 503 stopping from Submit after Close, got %v", err)
		}
	}
	if _, err := mgr.RemoveHistory([]string{snap.ID()}, false, false); err == nil {
		t.Fatalf("expected RemoveHistory after Close to fail")
	} else {
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Status != 503 {
			t.Fatalf("expected 503 stopping from RemoveHistory after Close, got %v", err)
		}
	}

	// Replacement manager immediately acquires owner.guard cleanly.
	mgr2, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatalf("replacement NewManager after Close: %v", err)
	}
	_ = mgr2.Close(context.Background())
}

// P1 #9: Persistence boundary validates IDs and refuses traversal.
func TestStoreConfinementRejectsTraversalIDs(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	for _, badID := range []string{"", "../escape", "sub/dir", `sub\dir`, "a..b", "bad id", strings.Repeat("a", MaxJobIDLength+1)} {
		err := SaveRecord(dir, &JobRecord{
			ID:      badID,
			Op:      "info/quick",
			Kind:    KindQuery,
			Status:  StatusSucceeded,
			Created: "2026-12-12T00:00:00+00:00",
		})
		if err == nil {
			t.Fatalf("SaveRecord accepted invalid ID %q", badID)
		}
	}
}

// P1 #10: Scheduler derives complete canonical write folders (beside-input, output file, symlink alias, unknown sentinel).
func TestSchedulerCanonicalWriteFoldersOverlap(t *testing.T) {
	t.Parallel()
	base := t.TempDir()
	realDir := filepath.Join(base, "real_out")
	if err := os.MkdirAll(realDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		aliasDir := filepath.Join(base, "alias_out")
		if err := os.Symlink(realDir, aliasDir); err != nil {
			t.Fatal(err)
		}
		f1 := normalizeWriteFolders(KindJob, nil, map[string]any{"outdir": realDir}, "")
		f2 := normalizeWriteFolders(KindJob, nil, map[string]any{"outdir": aliasDir}, "")
		if !foldersOverlap(f1, f2) {
			t.Fatalf("expected symlink alias %v and real dir %v to overlap", f2, f1)
		}
	}

	// Beside-input vs explicit output file in same directory must overlap.
	beside := normalizeWriteFolders(KindJob, nil, map[string]any{"input": filepath.Join(realDir, "sample.bam")}, "")
	outFile := normalizeWriteFolders(KindJob, nil, map[string]any{"output": filepath.Join(realDir, "result.vcf.gz")}, "")
	if !foldersOverlap(beside, outFile) {
		t.Fatalf("expected beside-input %v and explicit output file %v to overlap", beside, outFile)
	}

	// Unknown write folders (empty params, empty defaultOutdir) must overlap (sentinel "").
	unk1 := normalizeWriteFolders(KindJob, nil, map[string]any{}, "")
	unk2 := normalizeWriteFolders(KindJob, nil, map[string]any{}, "")
	if !foldersOverlap(unk1, unk2) {
		t.Fatalf("expected unspecified write folders %v and %v to overlap", unk1, unk2)
	}

	// End-to-end scheduler check with MaxJobs=2: two jobs writing beside same input cannot overlap!
	var activeCount, maxConcurrent atomic.Int32
	started := make(chan struct{}, 2)
	release := make(chan struct{})
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: t.TempDir(),
		MaxJobs:  2,
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				cur := activeCount.Add(1)
				for {
					prev := maxConcurrent.Load()
					if cur <= prev || maxConcurrent.CompareAndSwap(prev, cur) {
						break
					}
				}
				started <- struct{}{}
				<-release
				activeCount.Add(-1)
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	releaseWorker := sync.OnceFunc(func() { close(release) })
	defer releaseWorker()

	j1, err := mgr.Submit(SubmitRequest{Op: "reads/index", Kind: KindJob, Params: map[string]any{"input": filepath.Join(realDir, "a.bam")}})
	if err != nil {
		t.Fatal(err)
	}
	<-started
	j2, err := mgr.Submit(SubmitRequest{Op: "vcf/export", Kind: KindJob, Params: map[string]any{"output": filepath.Join(realDir, "b.tsv")}})
	if err != nil {
		t.Fatal(err)
	}
	if j2.Status() != StatusQueued {
		t.Fatalf("expected overlapping job j2 to queue behind j1, got status=%s", j2.Status())
	}
	releaseWorker()
	_, _ = mgr.Wait(context.Background(), j1.ID(), 5*time.Second)
	_, _ = mgr.Wait(context.Background(), j2.ID(), 5*time.Second)
	if maxConcurrent.Load() != 1 {
		t.Fatalf("overlapping writers ran concurrently: maxConcurrent=%d", maxConcurrent.Load())
	}
}

// P1 #11: Global SSE never misses a terminal transition between snapshot and registration.
func TestSubscribeGlobalDoesNotMissTerminalTransition(t *testing.T) {
	t.Parallel()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: t.TempDir(),
		MaxJobs:  4,
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				time.Sleep(time.Millisecond)
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	for i := 0; i < 40; i++ {
		snap, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery})
		if err != nil {
			t.Fatal(err)
		}
		sub := mgr.SubscribeGlobal(true)
		seenTerminal := false
		for _, ev := range sub.Replay() {
			if ev.JobID == snap.ID() && ev.Status.IsFinished() {
				seenTerminal = true
				break
			}
		}
		if !seenTerminal {
			timeout := time.After(3 * time.Second)
			for !seenTerminal {
				select {
				case ev, ok := <-sub.Events():
					if !ok {
						t.Fatalf("iteration %d: global subscription closed before terminal event for %s", i, snap.ID())
					}
					if ev.JobID == snap.ID() && ev.Status.IsFinished() {
						seenTerminal = true
					}
				case <-timeout:
					t.Fatalf("iteration %d: missed terminal transition on global SSE for %s", i, snap.ID())
				}
			}
		}
		sub.Unsubscribe()
	}
}

// P1 #12: Eviction and pruning call ForgetJob so EventHub memory stays bounded and reused IDs start fresh.
func TestEvictionAndPruneForgetHubHistoryAndAllowIDReuse(t *testing.T) {
	t.Parallel()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:      t.TempDir(),
		HistoryPolicy: HistoryPolicy{MinJobs: 2, MaxBytes: 1500},
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				fmt.Fprintln(stdout, `{"event":"progress","stage":"work","message":"step"}`)
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	// Submit more than MaxFinishedJobs+10 fast query jobs and verify hub tracked count stays bounded.
	total := MaxFinishedJobs + 10
	var firstID string
	for i := 0; i < total; i++ {
		id := fmt.Sprintf("00000000-0000-4000-8000-%012d", i+1)
		if i == 0 {
			firstID = id
		}
		snap, err := mgr.Submit(SubmitRequest{
			ID:     id,
			Op:     "info/quick",
			Kind:   KindQuery,
			Params: map[string]any{"pad": strings.Repeat("p", 300)},
		})
		if err != nil {
			t.Fatalf("Submit #%d: %v", i, err)
		}
		if _, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second); err != nil {
			t.Fatalf("Wait #%d: %v", i, err)
		}
	}

	if tracked := mgr.Events().TrackedJobCount(); tracked > MaxFinishedJobs {
		t.Fatalf("EventHub leaked rings after eviction/pruning: tracked=%d > MaxFinishedJobs=%d", tracked, MaxFinishedJobs)
	}

	// First job was pruned from disk AND forgotten from hub -> reusing its UUIDv4 MUST succeed with a fresh live ring!
	if _, err := mgr.Get(firstID); err == nil {
		t.Fatalf("expected oldest job %s to have been pruned by MaxBytes policy", firstID)
	}
	reused, err := mgr.Submit(SubmitRequest{ID: firstID, Op: "info/quick", Kind: KindQuery})
	if err != nil {
		t.Fatalf("reusing pruned job ID failed: %v", err)
	}
	finalReused, err := mgr.Wait(context.Background(), reused.ID(), 5*time.Second)
	if err != nil || finalReused.Status() != StatusSucceeded {
		t.Fatalf("reused job failed: snap=%v err=%v", finalReused, err)
	}
	sub, err := mgr.SubscribeJob(firstID, 0)
	if err != nil {
		t.Fatalf("SubscribeJob on reused ID: %v", err)
	}
	defer sub.Unsubscribe()
	replay := sub.Replay()
	if len(replay) == 0 || replay[len(replay)-1].Status != StatusSucceeded {
		t.Fatalf("expected fresh replay ending in succeeded for reused ID, got %+v", replay)
	}
}

// P1 #14 (write cap + streaming): BoundedLogWriter reserves marker space and caps completion notes;
// StreamJobLogInRoot handles >128 KiB split UTF-8 and split CRLF across chunks cleanly.
func TestBoundedLogReservesMarkerAndCapsCompletionNotes(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	root, err := openConfinedJobsRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()

	const capBytes int64 = 128
	bw, err := OpenBoundedLogInRoot(root, "20261212-000000-cap001.log", capBytes)
	if err != nil {
		t.Fatal(err)
	}
	bw.WriteLine("header line")
	bw.WriteLine(strings.Repeat("z", 500))
	if !bw.Truncated() {
		t.Fatalf("expected Truncated() == true")
	}
	if err := bw.Close(); err != nil {
		t.Fatal(err)
	}

	// Append completion notes through the exact same cap -> MUST NOT grow file past capBytes!
	rec := &JobRecord{
		ID:     "20261212-000000-cap001",
		Op:     "call/small",
		Status: StatusFailed,
		Error:  &JobError{Kind: "failure", Message: "very long technical details " + strings.Repeat("x", 300)},
	}
	AppendCompletionNotesInRoot(root, rec, time.Now(), capBytes)

	info, err := root.Stat("20261212-000000-cap001.log")
	if err != nil {
		t.Fatal(err)
	}
	if info.Size() > capBytes {
		t.Fatalf("log file exceeded hard cap: size=%d > cap=%d", info.Size(), capBytes)
	}

	// Multi-chunk streaming test (> 128 KiB) with split UTF-8 rune and split CRLF at the 64 KiB boundary.
	var payload bytes.Buffer
	payload.WriteString(strings.Repeat("a", 65535))
	payload.WriteString("\r\n") // '\r' at byte 65535, '\n' at byte 65536 (exact chunk split!)
	payload.WriteString(strings.Repeat("b", 65534))
	payload.WriteString("é") // 2-byte UTF-8 rune straddling 128 KiB boundary!
	payload.WriteString("tail-end\r\n")
	if err := writeFileAtomicallyInRoot(root, "stream.log", payload.Bytes(), 0o600); err != nil {
		t.Fatal(err)
	}

	var streamed bytes.Buffer
	var trunc bool
	if err := StreamJobLogInRoot(root, "stream.log", 0, 0, func(t bool) { trunc = t }, &streamed); err != nil {
		t.Fatalf("StreamJobLogInRoot: %v", err)
	}
	if trunc {
		t.Fatalf("expected truncated=false for full stream")
	}
	got := streamed.String()
	if strings.Contains(got, "\r") {
		t.Fatalf("streamed log still contains CR")
	}
	if strings.Contains(got, "\uFFFD") {
		t.Fatalf("split multi-byte UTF-8 rune corrupted across chunk boundary")
	}
	if !strings.HasSuffix(got, "étail-end\n") {
		t.Fatalf("unexpected streamed tail suffix: %q", got[len(got)-20:])
	}
}

// P1 #16: Orphan recovery, shutdown, and SIGTERM exits all record StatusInterrupted and survive pruning.
func TestInterruptedJobsPreservedThroughPruning(t *testing.T) {
	t.Parallel()
	base := t.TempDir()
	jobsDir := filepath.Join(base, "jobs")

	// Seed an orphaned running job before startup.
	orphanID := "20260101-000001-orph01"
	if err := SaveRecord(jobsDir, &JobRecord{
		Schema:  RecordSchema,
		ID:      orphanID,
		Op:      "call/small",
		Kind:    KindJob,
		Params:  map[string]any{},
		Status:  StatusRunning,
		Created: "2026-01-01T00:00:01+00:00",
	}); err != nil {
		t.Fatal(err)
	}

	started := make(chan string, 4)
	release := make(chan struct{})
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir:       jobsDir,
		MaxJobs:       1,
		HistoryPolicy: HistoryPolicy{MinJobs: 1, MaxBytes: 1200},
		CancelGrace:   100 * time.Millisecond,
		Spawner: funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			if spec.Request.Op == "sigterm/op" {
				return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, _ io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
					return -15, "SIGTERM"
				})
			}
			if spec.Request.Op == "block/op" {
				return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, _ io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
					started <- spec.JobID
					select {
					case <-termCh:
					case <-release:
					}
					return 130, ""
				})
			}
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		}),
	}))
	if err != nil {
		t.Fatal(err)
	}

	// 1. Orphan recovered as StatusInterrupted.
	orphSnap, err := mgr.Get(orphanID)
	if err != nil || orphSnap.Status() != StatusInterrupted {
		t.Fatalf("orphan status = %v err=%v, want interrupted", orphSnap, err)
	}

	// 2. SIGTERM unexpected exit recorded as StatusInterrupted.
	sigSnap, err := mgr.Submit(SubmitRequest{Op: "sigterm/op", Kind: KindQuery})
	if err != nil {
		t.Fatal(err)
	}
	sigFinal, err := mgr.Wait(context.Background(), sigSnap.ID(), 5*time.Second)
	if err != nil || sigFinal.Status() != StatusInterrupted {
		t.Fatalf("SIGTERM exit status = %s err=%v, want interrupted", sigFinal.Status(), err)
	}

	// 3. Submit several large succeeded jobs to push disk usage well over MaxBytes=1200 -> Prune runs.
	for i := 0; i < 6; i++ {
		s, err := mgr.Submit(SubmitRequest{
			Op:     "info/quick",
			Kind:   KindQuery,
			Params: map[string]any{"pad": strings.Repeat("x", 400)},
		})
		if err != nil {
			t.Fatal(err)
		}
		_, _ = mgr.Wait(context.Background(), s.ID(), 5*time.Second)
	}
	// Both interrupted records MUST survive pruning!
	if s, err := mgr.Get(orphanID); err != nil || s.Status() != StatusInterrupted {
		t.Fatalf("orphan interrupted record was pruned! snap=%v err=%v", s, err)
	}
	if s, err := mgr.Get(sigSnap.ID()); err != nil || s.Status() != StatusInterrupted {
		t.Fatalf("SIGTERM interrupted record was pruned! snap=%v err=%v", s, err)
	}

	// 4. Shutdown records BOTH running and queued jobs as StatusInterrupted.
	runJob, err := mgr.Submit(SubmitRequest{Op: "block/op", Kind: KindJob, Params: map[string]any{"outdir": filepath.Join(base, "out1")}})
	if err != nil {
		t.Fatal(err)
	}
	<-started
	queuedJob, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindJob, Params: map[string]any{"outdir": filepath.Join(base, "out1")}})
	if err != nil {
		t.Fatal(err)
	}
	defer close(release)
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	// Reload from disk and verify both running and queued jobs persisted as StatusInterrupted!
	recRun, err := ReadRecord(filepath.Join(jobsDir, runJob.ID()+".json"))
	if err != nil || recRun.Status != StatusInterrupted {
		t.Fatalf("shutdown running job persisted as %+v err=%v, want interrupted", recRun, err)
	}
	recQueued, err := ReadRecord(filepath.Join(jobsDir, queuedJob.ID()+".json"))
	if err != nil || recQueued.Status != StatusInterrupted {
		t.Fatalf("shutdown queued job persisted as %+v err=%v, want interrupted", recQueued, err)
	}
}

// P2: Desktop detail parity for analysis_key and guarded reference_download (omitted remotely).
func TestDesktopDetailAnalysisKeyAndGuardedReferenceDownload(t *testing.T) {
	t.Parallel()
	base := t.TempDir()
	allowedDir := filepath.Join(base, "allowed")
	outsideDir := filepath.Join(base, "outside")
	refLibDir := filepath.Join(allowedDir, "reference")
	if err := os.MkdirAll(refLibDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(outsideDir, 0o700); err != nil {
		t.Fatal(err)
	}

	jobsDir := filepath.Join(base, "jobs")
	spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
		return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
			fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
			return 0, ""
		})
	})

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}

	inputBAM := filepath.Join(allowedDir, "sample.bam")
	// Two runs of the same analysis with different attempt options must share the exact same analysis_key.
	j1, err := mgr.Submit(SubmitRequest{
		Op:   "call/small",
		Kind: KindJob,
		Params: map[string]any{
			"input":   inputBAM,
			"caller":  "bcftools",
			"outdir":  filepath.Join(allowedDir, "out1"),
			"network": "off",
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = mgr.Wait(context.Background(), j1.ID(), 5*time.Second)

	j2, err := mgr.Submit(SubmitRequest{
		Op:   "call/small",
		Kind: KindJob,
		Params: map[string]any{
			"input":       inputBAM,
			"caller":      "bcftools",
			"outdir":      filepath.Join(allowedDir, "out2"),
			"network":     "full",
			"restart":     true,
			"force_steps": []string{"call"},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = mgr.Wait(context.Background(), j2.ID(), 5*time.Second)

	// Reference library download inside Allowed vs outside Allowed.
	dlAllowed, err := mgr.Submit(SubmitRequest{
		Op:   "ref/get",
		Kind: KindJob,
		Params: map[string]any{
			"genome": "hs38",
			"ref":    refLibDir,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = mgr.Wait(context.Background(), dlAllowed.ID(), 5*time.Second)

	dlOutside, err := mgr.Submit(SubmitRequest{
		Op:   "ref/get",
		Kind: KindJob,
		Params: map[string]any{
			"genome": "hs38",
			"ref":    outsideDir,
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = mgr.Wait(context.Background(), dlOutside.ID(), 5*time.Second)

	checkDesktopAndRemote := func(m *Manager, label string) {
		t.Helper()
		desktop := make(map[string]JobDetail)
		for _, d := range m.Details("", true) {
			desktop[d.ID] = d
		}
		if desktop[j1.ID()].AnalysisKey == "" {
			t.Fatalf("%s: desktop detail missing analysis_key for finished analysis job", label)
		}
		if desktop[j1.ID()].AnalysisKey != desktop[j2.ID()].AnalysisKey {
			t.Fatalf("%s: analysis_key mismatch across retries: %q vs %q", label, desktop[j1.ID()].AnalysisKey, desktop[j2.ID()].AnalysisKey)
		}
		if rd := desktop[dlAllowed.ID()].ReferenceDownload; rd == nil || rd.Code != "hs38" || rd.Library != refLibDir {
			t.Fatalf("%s: expected guarded reference_download {hs38 %s}, got %+v", label, refLibDir, rd)
		}
		if rd := desktop[dlOutside.ID()].ReferenceDownload; rd != nil {
			t.Fatalf("%s: reference_download outside Allowed must be nil, got %+v", label, rd)
		}

		// Plain (no inputs) omits analysis_key; Remote omits BOTH analysis_key and reference_download!
		for _, d := range m.Details("", false) {
			if d.AnalysisKey != "" {
				t.Fatalf("%s: Detail(includeInputs=false) leaked analysis_key %q", label, d.AnalysisKey)
			}
		}
		for _, d := range m.RemoteDetails("") {
			if d.AnalysisKey != "" {
				t.Fatalf("%s: RemoteDetails leaked analysis_key %q", label, d.AnalysisKey)
			}
			if d.ReferenceDownload != nil {
				t.Fatalf("%s: RemoteDetails leaked reference_download %+v", label, d.ReferenceDownload)
			}
		}
	}

	checkDesktopAndRemote(mgr, "admission")
	_ = mgr.Close(context.Background())

	// Restart manager from disk and verify recovery also restores analysis_key + guarded reference_download!
	mgrReloaded, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir: jobsDir,
		Allowed: []string{allowedDir},
		Spawner: spawner,
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgrReloaded.Close(context.Background())
	checkDesktopAndRemote(mgrReloaded, "recovery")
}

func TestPersistFinishedDoesNotResurrectRetiredRecord(t *testing.T) {
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: t.TempDir()}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	rec := &JobRecord{Schema: RecordSchema, ID: "20260101-000001-aaaaaa", Op: "info/quick", Kind: KindQuery, Status: StatusSucceeded, Created: "2026-01-01T00:00:00Z"}
	mgr.mu.Lock()
	mgr.setUnsavedLocked(rec.Clone())
	mgr.mu.Unlock()
	if err := mgr.persistFinished(nil); err != nil {
		t.Fatal(err)
	}
	if _, err := mgr.RemoveHistory([]string{rec.ID}, false, false); err != nil {
		t.Fatal(err)
	}
	if err := mgr.persistFinished(rec); err != nil {
		t.Fatal(err)
	}
	got, err := mgr.history.Get(rec.ID)
	if err != nil || got != nil {
		t.Fatalf("retired record resurrected: %+v, %v", got, err)
	}
}

func TestCancelSubmittingIsNotFinished(t *testing.T) {
	mgr := newGlobalRemovalTestManager(t)
	observed := false
	mgr.onBatchRecordSaved = func(_ int, id string) {
		observed = true
		_, err := mgr.Cancel(id, true)
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Code != "job_submitting" {
			t.Errorf("admitted batch member cancellation: %v", err)
		}
	}
	if _, err := mgr.SubmitBatch([]SubmitRequest{{ID: "11111111-1111-4111-8111-111111111111", Op: "info/quick", Kind: KindQuery}}); err != nil {
		t.Fatal(err)
	}
	if !observed {
		t.Fatal("batch persistence hook not reached")
	}
}

func TestCancelNonterminalDiskRecordIsNotFinished(t *testing.T) {
	mgr := newGlobalRemovalTestManager(t)
	id := "20260101-000002-bbbbbb"
	if err := mgr.history.Save(&JobRecord{Schema: RecordSchema, ID: id, Op: "info/quick", Kind: KindQuery, Status: StatusQueued, Created: "2026-01-01T00:00:00Z"}); err != nil {
		t.Fatal(err)
	}
	for _, strict := range []bool{false, true} {
		_, err := mgr.Cancel(id, strict)
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Code != "job_submitting" {
			t.Fatalf("nonterminal disk fallback strict=%v: %v", strict, err)
		}
	}
}

type contextBlockedSpawner struct {
	entered chan struct{}
	release chan struct{}
}

func (s *contextBlockedSpawner) Spawn(ctx context.Context, _ WorkerLaunchSpec) (WorkerProcess, error) {
	close(s.entered)
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case <-s.release:
		return nil, errors.New("test released spawn")
	}
}
func TestCloseCancelsUnpublishedSpawn(t *testing.T) {
	spawner := &contextBlockedSpawner{entered: make(chan struct{}), release: make(chan struct{})}
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{StateDir: t.TempDir(), Spawner: spawner}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())
	defer close(spawner.release)
	if _, err := mgr.Submit(SubmitRequest{Op: "info/quick", Kind: KindQuery}); err != nil {
		t.Fatal(err)
	}
	select {
	case <-spawner.entered:
	case <-time.After(5 * time.Second):
		t.Fatal("spawn not reached")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- mgr.Close(ctx) }()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Close did not cancel in-progress spawn")
	}
}
