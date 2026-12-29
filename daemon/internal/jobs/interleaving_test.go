package jobs

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func newInterleavingManager(t *testing.T, spawner WorkerSpawner, maxJobs int) *Manager {
	t.Helper()
	tmp := t.TempDir()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		JobsDir:           filepath.Join(tmp, "jobs"),
		MaxJobs:           maxJobs,
		Spawner:           spawner,
		CancelGrace:       2 * time.Second,
		KillGrace:         200 * time.Millisecond,
		DesktopDataDir:    filepath.Join(tmp, "desktop-data"),
		ServerActivityDir: filepath.Join(tmp, "server-activity"),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	t.Cleanup(func() {
		_ = mgr.Close(context.Background())
	})
	return mgr
}

// TestInterleavingCancelDuringSpawnBeforeWorkerPublished deterministically forces
// Cancel() to execute while launchWorker is still blocked inside spawner.Spawn()
// (before aw.worker is published). launchWorker must then observe aborted==true,
// terminate the freshly spawned worker, and settle the job as StatusCancelled.
func TestInterleavingCancelDuringSpawnBeforeWorkerPublished(t *testing.T) {
	spawnEntered := make(chan struct{})
	releaseSpawn := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseSpawn) }) }
	var terminated atomic.Bool

	spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
		close(spawnEntered)
		<-releaseSpawn
		return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, _ io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
			<-termCh
			terminated.Store(true)
			return CancelledExitCode, ""
		})
	})

	mgr := newInterleavingManager(t, spawner, 1)
	// Register barrier release AFTER newInterleavingManager so LIFO t.Cleanup unblocks
	// Spawn() BEFORE mgr.Close() waits on workers if any assertion fails early.
	t.Cleanup(release)

	snap, err := mgr.Submit(SubmitRequest{
		Op:     "bam/stats",
		Params: map[string]any{"outdir": t.TempDir()},
	})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	sub, err := mgr.SubscribeJob(snap.ID(), 0)
	if err != nil {
		t.Fatalf("SubscribeJob: %v", err)
	}
	defer sub.Unsubscribe()

	// Pause launchWorker inside Spawn() before aw.worker is assigned.
	<-spawnEntered

	cancelSnap, err := mgr.Cancel(snap.ID(), true)
	if err != nil {
		t.Fatalf("Cancel while spawning: %v", err)
	}
	if cancelSnap.Record().CancelRequested == nil {
		t.Fatalf("expected CancelRequested to be stamped")
	}

	// Release Spawn() and wait for the worker to be aborted and reaped.
	release()

	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if finalSnap.Status() != StatusCancelled {
		t.Fatalf("expected StatusCancelled, got %s (err=%+v)", finalSnap.Status(), finalSnap.Error())
	}
	if rec := finalSnap.Record(); rec.Started != nil {
		t.Fatalf("job aborted before request delivery should clear Started, got %v", *rec.Started)
	}

	// Drain SSE events and confirm cancelling -> cancelled sequence closed the stream.
	var statuses []Status
	for _, ev := range sub.Replay() {
		if ev.Type == "status" {
			statuses = append(statuses, ev.Status)
		}
	}
	for ev := range sub.Events() {
		if ev.Type == "status" {
			statuses = append(statuses, ev.Status)
		}
	}
	sawCancelling, sawCancelled := false, false
	for _, st := range statuses {
		if st == StatusCancelling {
			sawCancelling = true
		}
		if st == StatusCancelled {
			sawCancelled = true
		}
	}
	if !sawCancelling || !sawCancelled {
		t.Fatalf("expected cancelling and cancelled SSE events, got %v", statuses)
	}
}

// TestInterleavingCancelAfterResultEmittedPreservesSucceeded forces Cancel() to arrive
// AFTER the worker has written a successful result event on stdout (and ReadWorkerStream
// has consumed it, proven deterministically via a follow-up progress event on SSE) and
// BEFORE the worker process exits. completeWorker must preserve StatusSucceeded.
func TestInterleavingCancelAfterResultEmittedPreservesSucceeded(t *testing.T) {
	releaseExit := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseExit) }) }

	spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
		return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
			// Emit the result first, then a marker progress event so the test knows
			// ReadWorkerStream has already processed the result line (zero sleep!).
			_, _ = io.WriteString(stdout, `{"event":"result","result":{"status":"ok","exit_code":0,"details":{"kept":true}}}`+"\n")
			_, _ = io.WriteString(stdout, `{"event":"progress","stage":"result_flushed","message":"flushed"}`+"\n")
			<-releaseExit
			return 0, ""
		})
	})

	mgr := newInterleavingManager(t, spawner, 1)
	t.Cleanup(release)

	snap, err := mgr.Submit(SubmitRequest{
		Op:     "bam/stats",
		Params: map[string]any{"outdir": t.TempDir()},
	})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}
	sub, err := mgr.SubscribeJob(snap.ID(), 0)
	if err != nil {
		t.Fatalf("SubscribeJob: %v", err)
	}
	defer sub.Unsubscribe()

	// Wait deterministically for the marker progress event proving result was already received.
	sawFlushed := false
	for _, ev := range sub.Replay() {
		if ev.Type == "progress" && ev.Stage == "result_flushed" {
			sawFlushed = true
		}
	}
	for !sawFlushed {
		ev, ok := <-sub.Events()
		if !ok {
			t.Fatalf("SSE stream closed before result_flushed marker")
		}
		if ev.Type == "progress" && ev.Stage == "result_flushed" {
			sawFlushed = true
		}
	}

	// Cancel races right before the worker exits cleanly.
	if _, err := mgr.Cancel(snap.ID(), true); err != nil {
		t.Fatalf("Cancel: %v", err)
	}
	release()

	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if finalSnap.Status() != StatusSucceeded {
		t.Fatalf("expected StatusSucceeded when result already emitted, got %s (err=%+v)", finalSnap.Status(), finalSnap.Error())
	}
	finalRec := finalSnap.Record()
	details, _ := finalRec.Result["details"].(map[string]any)
	if kept, _ := details["kept"].(bool); !kept {
		t.Fatalf("expected result payload preserved, got %#v", finalRec.Result)
	}
}

// TestInterleavingExclusiveRemovalAdmissionAndRollback pauses a bam/remove-source Submit
// inside CheckRemoveSource while conversionGuard.removalJobID is reserved, proving that
// concurrent Submit and SubmitBatch fail with 409 in_use and that admission rollback
// cleanly releases the exclusive reservation so subsequent jobs succeed.
func TestInterleavingExclusiveRemovalAdmissionAndRollback(t *testing.T) {
	outDir := t.TempDir()
	srcPath := filepath.Join(outDir, "source.bam")
	if err := os.WriteFile(srcPath, []byte("bam"), 0o600); err != nil {
		t.Fatal(err)
	}

	spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
		return newFakeWorker(spec, func(_ context.Context, req WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
			var res map[string]any
			switch req.Op {
			case "reads/convert":
				res = map[string]any{
					"status":    "ok",
					"exit_code": 0,
					"details": map[string]any{
						"conversion": map[string]any{
							"source":      []any{map[string]any{"path": srcPath}},
							"destination": filepath.Join(outDir, "dest.cram"),
						},
					},
				}
			case VerifyConversionOp:
				res = map[string]any{
					"status":    "ok",
					"exit_code": 0,
					"details": map[string]any{
						"verification": map[string]any{
							"status":    defaultJobsPolicy.ConversionRequiredStatus(),
							"removable": true,
							"source":    []any{map[string]any{"path": srcPath}},
						},
					},
				}
			default:
				res = map[string]any{"status": "ok", "exit_code": 0}
			}
			line, _ := json.Marshal(map[string]any{"event": "result", "result": res})
			_, _ = stdout.Write(append(line, '\n'))
			return 0, ""
		})
	})

	mgr := newInterleavingManager(t, spawner, 2)

	// 1. Produce sealed conversion + verification evidence in this session.
	convSnap, err := mgr.Submit(SubmitRequest{Op: "reads/convert", Params: map[string]any{"to": "cram", "outdir": outDir}})
	if err != nil {
		t.Fatalf("submit conversion: %v", err)
	}
	if s, err := mgr.Wait(context.Background(), convSnap.ID(), 5*time.Second); err != nil || s.Status() != StatusSucceeded {
		t.Fatalf("conversion wait: snap=%+v err=%v", s, err)
	}

	verifySnap, err := mgr.Submit(SubmitRequest{
		Op:     VerifyConversionOp,
		Params: map[string]any{"conversion_job_id": convSnap.ID(), "outdir": outDir},
	})
	if err != nil {
		t.Fatalf("submit verification: %v", err)
	}
	if s, err := mgr.Wait(context.Background(), verifySnap.ID(), 5*time.Second); err != nil || s.Status() != StatusSucceeded {
		t.Fatalf("verification wait: snap=%+v err=%v", s, err)
	}

	// 2. Start bam/remove-source and pause inside CheckRemoveSource while removalJobID is reserved.
	checkEntered := make(chan struct{})
	releaseCheck := make(chan struct{})
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseCheck) }) }
	t.Cleanup(release)

	removeErrCh := make(chan error, 1)
	go func() {
		_, err := mgr.Submit(SubmitRequest{
			Op:     RemoveSourceOp,
			Params: map[string]any{"verification_job_id": verifySnap.ID(), "confirmed": true, "outdir": outDir},
			CheckRemoveSource: func([]string) error {
				close(checkEntered)
				<-releaseCheck
				return &RequestError{Status: http.StatusForbidden, Code: "lab_original_protected", Message: "Protected."}
			},
		})
		removeErrCh <- err
	}()
	select {
	case <-checkEntered:
	case err := <-removeErrCh:
		t.Fatalf("RemoveSourceOp failed before reaching CheckRemoveSource: %v", err)
	}

	// 3. While exclusive removal is reserving the server, normal Submit and SubmitBatch must get 409 in_use.
	if _, err := mgr.Submit(SubmitRequest{Op: "bam/stats", Params: map[string]any{"outdir": outDir}}); err == nil {
		t.Fatal("expected normal Submit to fail with 409 in_use during exclusive removal reservation")
	} else {
		var re *RequestError
		if !errors.As(err, &re) || re.Status != http.StatusConflict || re.Code != "in_use" {
			t.Fatalf("expected 409 in_use, got %v", err)
		}
	}
	batchID, _ := randomUUIDv4()
	if _, err := mgr.SubmitBatch([]SubmitRequest{{ID: batchID, Op: "bam/stats", Params: map[string]any{"outdir": outDir}}}); err == nil {
		t.Fatal("expected SubmitBatch to fail with 409 in_use during exclusive removal reservation")
	} else {
		var re *RequestError
		if !errors.As(err, &re) || re.Status != http.StatusConflict || re.Code != "in_use" {
			t.Fatalf("expected 409 in_use for SubmitBatch, got %v", err)
		}
	}

	// 4. Reject remove-source and verify reservation rolls back cleanly.
	release()
	if err := <-removeErrCh; err == nil {
		t.Fatal("expected CheckRemoveSource error")
	}

	afterSnap, err := mgr.Submit(SubmitRequest{Op: "bam/stats", Params: map[string]any{"outdir": outDir}})
	if err != nil {
		t.Fatalf("expected normal Submit to succeed after removal rollback, got %v", err)
	}
	if s, err := mgr.Wait(context.Background(), afterSnap.ID(), 5*time.Second); err != nil || s.Status() != StatusSucceeded {
		t.Fatalf("post-rollback job failed: snap=%+v err=%v", s, err)
	}
}

// TestInterleavingDuplicateClientUUIDAdmission races N goroutines submitting the exact
// same client UUIDv4 from a channel barrier and proves strictly one is admitted while
// all duplicates fail with 409 job_id_in_use.
func TestInterleavingDuplicateClientUUIDAdmission(t *testing.T) {
	spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
		return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
			_, _ = io.WriteString(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`+"\n")
			return 0, ""
		})
	})

	mgr := newInterleavingManager(t, spawner, 2)
	sharedID, err := randomUUIDv4()
	if err != nil {
		t.Fatal(err)
	}
	outDir := t.TempDir()

	const contenders = 6
	start := make(chan struct{})
	errs := make([]error, contenders)
	var wg sync.WaitGroup
	for i := range contenders {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			_, errs[idx] = mgr.Submit(SubmitRequest{
				ID:     sharedID,
				Op:     "bam/stats",
				Params: map[string]any{"outdir": outDir},
			})
		}(i)
	}
	close(start)
	wg.Wait()

	succeeded := 0
	for _, serr := range errs {
		if serr == nil {
			succeeded++
			continue
		}
		var re *RequestError
		if !errors.As(serr, &re) || re.Status != http.StatusConflict || re.Code != "job_id_in_use" {
			t.Fatalf("expected 409 job_id_in_use for duplicate submission, got %v", serr)
		}
	}
	if succeeded != 1 {
		t.Fatalf("expected strictly 1 admitted submission, got %d (errs=%v)", succeeded, errs)
	}
	finalSnap, err := mgr.Wait(context.Background(), sharedID, 5*time.Second)
	if err != nil || finalSnap.Status() != StatusSucceeded {
		t.Fatalf("admitted job did not finish cleanly: snap=%+v err=%v", finalSnap, err)
	}
}

// TestInterleavingEventHubSubscribePublishOverflowAndClose verifies non-blocking SSE
// fan-out under concurrent Subscribe/Publish/Unsubscribe/Close: slow subscribers overflow
// and disconnect cleanly without stalling Publish or fast/global subscribers, and a late
// subscriber joining mid-stream receives strictly contiguous, duplicate-free Seq 1..N
// across the unfiltered replay -> live handoff.
func TestInterleavingEventHubSubscribePublishOverflowAndClose(t *testing.T) {
	t.Run("slow-subscriber-overflow", func(t *testing.T) {
		hub := NewEventHub(EventHubOptions{
			MaxHistoryPerJob: 32,
			SubscriberBuffer: 1,
		})
		defer hub.Close()

		const jobID = "20260417-120000-abcdef"
		slowSub := hub.SubscribeJob(jobID, 0, nil)
		defer slowSub.Unsubscribe()
		fastSub := hub.SubscribeJob(jobID, 0, nil)
		defer fastSub.Unsubscribe()
		globalSub := hub.SubscribeGlobal(nil)
		defer globalSub.Unsubscribe()

		// Drain fastSub and globalSub synchronously step-by-step (zero sleep) while slowSub
		// never reads, proving Publish never blocks and slowSub disconnects cleanly on overflow.
		fastAck := make(chan int64, 1)
		go func() {
			for ev := range fastSub.Events() {
				fastAck <- ev.Seq
			}
			close(fastAck)
		}()
		globalAck := make(chan int64, 1)
		go func() {
			for ev := range globalSub.Events() {
				globalAck <- ev.Seq
			}
			close(globalAck)
		}()

		const totalProgress = 8
		var wantSeq int64
		publishAndAck := func(ev JobEvent) {
			wantSeq++
			hub.Publish(jobID, "bam/stats", ev, nil)
			gotFast, ok := <-fastAck
			if !ok || gotFast != wantSeq {
				t.Fatalf("fastSub ack mismatch: ok=%v got=%d want=%d", ok, gotFast, wantSeq)
			}
			gotGlobal, gok := <-globalAck
			if !gok || gotGlobal != wantSeq {
				t.Fatalf("globalSub ack mismatch: ok=%v got=%d want=%d", gok, gotGlobal, wantSeq)
			}
		}
		publishAndAck(JobEvent{Type: "status", Status: StatusRunning})
		for i := 1; i <= totalProgress; i++ {
			publishAndAck(JobEvent{Type: "progress", Stage: fmt.Sprintf("s%d", i)})
		}
		publishAndAck(JobEvent{Type: "status", Status: StatusSucceeded})

		// Terminal event must close fastSub immediately.
		if _, open := <-fastAck; open {
			t.Fatal("expected fastSub channel to close after terminal status event")
		}
		hub.Close()
		if _, open := <-globalAck; open {
			t.Fatal("expected globalSub channel to close after hub.Close()")
		}
		if !slowSub.Overflowed() {
			t.Fatal("expected slow subscriber with buffer=1 to overflow and disconnect cleanly")
		}
	})

	t.Run("replay-to-live-handoff", func(t *testing.T) {
		const totalProgress = 12
		hub := NewEventHub(EventHubOptions{
			MaxHistoryPerJob: 32,
			SubscriberBuffer: 32,
		})
		defer hub.Close()

		const jobID = "20260417-120001-123456"
		var lateWG sync.WaitGroup
		var rawSeqs []int64
		midBarrier := make(chan struct{})
		lateSubscribed := make(chan struct{})
		var midOnce sync.Once
		releaseMid := func() { midOnce.Do(func() { close(midBarrier) }) }
		t.Cleanup(releaseMid)

		lateWG.Add(1)
		go func() {
			defer lateWG.Done()
			<-midBarrier
			sub := hub.SubscribeJob(jobID, 0, nil)
			defer sub.Unsubscribe()
			close(lateSubscribed)
			// Capture raw unfiltered replay + live sequences so any duplicate, missing, or
			// out-of-order delivery is caught immediately.
			for _, ev := range sub.Replay() {
				rawSeqs = append(rawSeqs, ev.Seq)
			}
			for ev := range sub.Events() {
				rawSeqs = append(rawSeqs, ev.Seq)
			}
		}()

		hub.Publish(jobID, "bam/stats", JobEvent{Type: "status", Status: StatusRunning}, nil)
		for i := 1; i <= totalProgress; i++ {
			if i == 6 {
				releaseMid()
				<-lateSubscribed
			}
			hub.Publish(jobID, "bam/stats", JobEvent{Type: "progress", Stage: fmt.Sprintf("s%d", i)}, nil)
		}
		hub.Publish(jobID, "bam/stats", JobEvent{Type: "status", Status: StatusSucceeded}, nil)

		lateWG.Wait()
		if len(rawSeqs) != totalProgress+2 {
			t.Fatalf("expected unfiltered replay+live to contain strictly %d events, got %d (%v)", totalProgress+2, len(rawSeqs), rawSeqs)
		}
		for i := range rawSeqs {
			if rawSeqs[i] != int64(i+1) {
				t.Fatalf("gap, duplicate, or reordering in unfiltered replay+live at index %d: %v", i, rawSeqs)
			}
		}
	})
}

// TestInterleavingAdmissionAndWorkspaceLeaseStaleReclamation verifies that concurrent
// callers reclaim dead-PID remove-*/move-* markers cleanly while respecting live markers
// with 409 Conflict and leaving zero orphan markers behind.
func TestInterleavingAdmissionAndWorkspaceLeaseStaleReclamation(t *testing.T) {
	tmp := t.TempDir()
	actDir := filepath.Join(tmp, "server-activity")
	desktopDir := filepath.Join(tmp, "desktop-data")
	wsActDir := filepath.Join(desktopDir, "workspace-activity")
	if err := os.MkdirAll(actDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(wsActDir, 0o700); err != nil {
		t.Fatal(err)
	}

	// Plant stale markers with a guaranteed-dead high PID.
	staleAdm := filepath.Join(actDir, "remove-999999999-1-deadbeefdeadbeef")
	staleMove := filepath.Join(wsActDir, "move-999999999-00000000-0000-4000-8000-000000000001")
	if err := os.WriteFile(staleAdm, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(staleMove, nil, 0o600); err != nil {
		t.Fatal(err)
	}

	const workers = 6
	start := make(chan struct{})
	admLeases := make([]*AdmissionLease, workers)
	wsLeases := make([]*WorkspaceLease, workers)
	admErrs := make([]error, workers)
	wsErrs := make([]error, workers)
	var wg sync.WaitGroup
	for i := range workers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			admLeases[idx], admErrs[idx] = AcquireJobAdmissionInDir(actDir, false)
			wsLeases[idx], wsErrs[idx] = HoldWorkspaceInDir(desktopDir)
		}(i)
	}
	close(start)
	wg.Wait()

	for i := range workers {
		if admErrs[i] != nil {
			t.Fatalf("worker %d AcquireJobAdmissionInDir failed after stale marker: %v", i, admErrs[i])
		}
		if wsErrs[i] != nil {
			t.Fatalf("worker %d HoldWorkspaceInDir failed after stale marker: %v", i, wsErrs[i])
		}
		admLeases[i].Release()
		wsLeases[i].Release()
	}

	if entries, err := os.ReadDir(actDir); err != nil || len(entries) != 0 {
		t.Fatalf("expected empty server-activity dir after release, got entries=%v err=%v", entries, err)
	}
	if entries, err := os.ReadDir(wsActDir); err != nil || len(entries) != 0 {
		t.Fatalf("expected empty workspace-activity dir after release, got entries=%v err=%v", entries, err)
	}

	// Verify a LIVE exclusive remove lease blocks concurrent non-exclusive job admission
	// and cleans up the contender's own transient marker on refusal.
	excl, err := AcquireJobAdmissionInDir(actDir, true)
	if err != nil {
		t.Fatalf("acquire exclusive lease: %v", err)
	}
	defer excl.Release()

	if _, err := AcquireJobAdmissionInDir(actDir, false); err == nil {
		t.Fatal("expected 409 in_use while exclusive removal lease is live")
	} else {
		var re *RequestError
		if !errors.As(err, &re) || re.Status != http.StatusConflict || re.Code != "in_use" {
			t.Fatalf("expected 409 in_use, got %v", err)
		}
	}
	entries, err := os.ReadDir(actDir)
	if err != nil || len(entries) != 1 || entries[0].Name() != excl.Name() {
		t.Fatalf("expected only exclusive marker to remain after refused admission, got %v (err=%v)", entries, err)
	}
}

// TestHelperWarmPreflightWorker acts as a lightweight real subprocess implementing
// the plan_helper --serve protocol for deterministic preflightWorkerPool interleaving tests.
func TestHelperWarmPreflightWorker(t *testing.T) {
	if os.Getenv("GO_WANT_HELPER_WARM_PREFLIGHT") != "1" {
		return
	}
	fmt.Println(`{"ready":true,"protocol":1}`)
	br := bufio.NewReader(os.Stdin)
	blockOnce := os.Getenv("HELPER_PREFLIGHT_BLOCK") == "1"
	for {
		line, err := br.ReadBytes('\n')
		if len(line) > 0 {
			if blockOnce {
				// Signal arrival via zero-sleep loopback dial, then block until stdin closes / terminated.
				if addr := os.Getenv("HELPER_PREFLIGHT_SIGNAL_ADDR"); addr != "" {
					if c, derr := net.DialTimeout("tcp", addr, 2*time.Second); derr == nil {
						_ = c.Close()
					}
				}
				_, _ = io.Copy(io.Discard, br)
				os.Exit(0)
			}
			fmt.Println(`{"ok":true,"data":{"pong":true}}`)
		}
		if err != nil {
			os.Exit(0)
		}
	}
}

// TestInterleavingPreflightPoolConcurrentInvokeReapAndClose races concurrent invokeWarm
// calls exceeding warmPreflightMaxIdle, reapExpired(), and Close() against real helper
// subprocesses, proving FIFO idle eviction, zero race conditions, and clean shutdown with
// zero leaked active or idle workers (#2294).
func TestInterleavingPreflightPoolConcurrentInvokeReapAndClose(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	baseArgs := []string{"-test.run=^TestHelperWarmPreflightWorker$", "--"}
	baseEnv := append(os.Environ(), "GO_WANT_HELPER_WARM_PREFLIGHT=1")
	payload := []byte(`{"action":"list_ops"}` + "\n")

	t.Run("burst-eviction-and-concurrent-reap", func(t *testing.T) {
		eval := &PythonPreflightEvaluator{Timeout: 5 * time.Second}
		defer eval.Close()

		const callers = warmPreflightMaxIdle + 3
		start := make(chan struct{})
		errs := make([]error, callers)
		var wg sync.WaitGroup
		for i := range callers {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				<-start
				raw, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", baseEnv, "list_ops", payload, 4096)
				if ierr != nil {
					errs[idx] = ierr
					return
				}
				if string(raw) != `{"pong":true}` {
					errs[idx] = fmt.Errorf("unexpected response %s", raw)
				}
			}(i)
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			eval.pool.reapExpired()
		}()
		close(start)
		wg.Wait()

		for i, cerr := range errs {
			if cerr != nil {
				t.Fatalf("caller %d failed: %v", i, cerr)
			}
		}

		eval.pool.mu.Lock()
		idle := len(eval.pool.idle)
		active := len(eval.pool.active)
		eval.pool.mu.Unlock()
		if active != 0 || idle > warmPreflightMaxIdle {
			t.Fatalf("pool invariants violated: idle=%d (max %d) active=%d", idle, warmPreflightMaxIdle, active)
		}

		// Deterministic FIFO eviction check: ensure pool holds warmPreflightMaxIdle workers,
		// spawn one additional real worker, check it in, and assert exact FIFO survivor
		// identities AND completion of the evicted oldest worker's termination.
		serveArgs := append(append([]string(nil), baseArgs...), "--serve")
		key := warmWorkerKey(exe, serveArgs, "", baseEnv)
		for {
			eval.pool.mu.Lock()
			need := warmPreflightMaxIdle - len(eval.pool.idle)
			eval.pool.mu.Unlock()
			if need <= 0 {
				break
			}
			w, serr := eval.spawnWarmPreflightWorker(context.Background(), exe, serveArgs, "", baseEnv, key)
			if serr != nil {
				t.Fatalf("spawnWarmPreflightWorker fill: %v", serr)
			}
			eval.pool.checkin(w)
		}
		eval.pool.mu.Lock()
		evictedOldest := eval.pool.idle[0]
		expectedKept := append([]*warmPreflightWorker(nil), eval.pool.idle[1:]...)
		eval.pool.mu.Unlock()

		newest, serr := eval.spawnWarmPreflightWorker(context.Background(), exe, serveArgs, "", baseEnv, key)
		if serr != nil {
			t.Fatalf("spawnWarmPreflightWorker newest: %v", serr)
		}
		eval.pool.checkin(newest)

		// Evicted oldest worker must complete termination cleanly.
		select {
		case <-evictedOldest.done:
		case <-time.After(5 * time.Second):
			t.Fatalf("evicted oldest worker (pid=%d) did not terminate cleanly", evictedOldest.cmd.Process.Pid)
		}

		expectedIdle := append(expectedKept, newest)
		eval.pool.mu.Lock()
		gotIdle := append([]*warmPreflightWorker(nil), eval.pool.idle...)
		eval.pool.mu.Unlock()
		if len(gotIdle) != len(expectedIdle) {
			t.Fatalf("FIFO idle count mismatch: got %d want %d", len(gotIdle), len(expectedIdle))
		}
		for i := range expectedIdle {
			if gotIdle[i] != expectedIdle[i] {
				t.Fatalf("FIFO survivor[%d] mismatch: got pid=%d want pid=%d", i, gotIdle[i].cmd.Process.Pid, expectedIdle[i].cmd.Process.Pid)
			}
		}

		eval.Close()
		eval.pool.mu.Lock()
		idleAfter := len(eval.pool.idle)
		activeAfter := len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idleAfter != 0 || activeAfter != 0 {
			t.Fatalf("expected 0 idle/active workers after Close, got idle=%d active=%d", idleAfter, activeAfter)
		}
	})

	t.Run("close-terminates-in-flight-invoke", func(t *testing.T) {
		eval := &PythonPreflightEvaluator{Timeout: 5 * time.Second}
		ln, lerr := net.Listen("tcp", "127.0.0.1:0")
		if lerr != nil {
			t.Fatalf("net.Listen: %v", lerr)
		}

		invokeCtx, invokeCancel := context.WithCancel(context.Background())
		errCh := make(chan error, 1)
		var goroutineDone sync.WaitGroup
		t.Cleanup(func() {
			invokeCancel()
			_ = ln.Close()
			eval.Close()
			goroutineDone.Wait()
		})

		accepted := make(chan struct{})
		goroutineDone.Add(1)
		go func() {
			defer goroutineDone.Done()
			if c, aerr := ln.Accept(); aerr == nil {
				_ = c.Close()
				close(accepted)
			}
		}()

		blockEnv := append(append([]string(nil), baseEnv...), "HELPER_PREFLIGHT_BLOCK=1", "HELPER_PREFLIGHT_SIGNAL_ADDR="+ln.Addr().String())

		goroutineDone.Add(1)
		go func() {
			defer goroutineDone.Done()
			_, ierr := eval.invokeWarm(invokeCtx, exe, baseArgs, "", blockEnv, "list_ops", payload, 4096)
			errCh <- ierr
		}()

		// Wait deterministically (zero sleep) until the worker is registered active and has received the request.
		select {
		case <-accepted:
		case ierr := <-errCh:
			t.Fatalf("invokeWarm exited early before Close: %v", ierr)
		case <-time.After(5 * time.Second):
			invokeCancel()
			eval.Close()
			t.Fatal("timed out waiting for helper worker to signal request arrival")
		}

		eval.Close()
		ierr := <-errCh
		var re *RequestError
		if !errors.As(ierr, &re) || (re.Code != "preflight_cancelled" && re.Code != "preflight_unavailable") {
			t.Fatalf("expected preflight_cancelled/unavailable after Close, got %v", ierr)
		}

		// Subsequent call on closed pool must immediately return 503 preflight_cancelled.
		_, postErr := eval.invokeWarm(context.Background(), exe, baseArgs, "", baseEnv, "list_ops", payload, 4096)
		if !errors.As(postErr, &re) || re.Status != http.StatusServiceUnavailable || re.Code != "preflight_cancelled" {
			t.Fatalf("expected 503 preflight_cancelled after Close, got %v", postErr)
		}
	})
}

type setupRequiredSpawner struct{}

func (setupRequiredSpawner) Spawn(context.Context, WorkerLaunchSpec) (WorkerProcess, error) {
	return nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "setup_required", Message: "Run Setup again to repair the saved WGS Extract environment."}
}
func TestWorkerLaunchPreservesSetupRequiredCode(t *testing.T) {
	mgr := newInterleavingManager(t, setupRequiredSpawner{}, 1)
	snap, err := mgr.Submit(SubmitRequest{Op: "bam/stats", Params: map[string]any{"outdir": t.TempDir()}})
	if err != nil {
		t.Fatal(err)
	}
	sub, err := mgr.SubscribeJob(snap.ID(), 0)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()
	waitForEvent(t, sub, func(ev JobEvent) bool { return ev.Type == "status" && ev.Status == StatusFailed })
	snap, err = mgr.Get(snap.ID())
	if err != nil {
		t.Fatal(err)
	}
	failure := snap.Record().Error
	if failure == nil || failure.Code == nil || *failure.Code != "setup_required" {
		t.Fatalf("lost Setup error code: %+v", failure)
	}
}

func TestInterleavingQueuedConfigFingerprint(t *testing.T) {
	for _, action := range []string{"start", "rebind", "cancel", "close"} {
		t.Run(action, func(t *testing.T) {
			firstRunning := make(chan struct{})
			firstDone := make(chan struct{})
			var runs atomic.Int32
			mgr := newInterleavingManager(t, newClockedResultSpawner(func(WorkerLaunchSpec) map[string]any {
				if runs.Add(1) == 1 {
					close(firstRunning)
					<-firstDone
				}
				return nil
			}), 1)
			finishFirst := sync.OnceFunc(func() { close(firstDone) })
			t.Cleanup(finishFirst)
			mgr.SetConfigFingerprint(func() ConfigFingerprints { return ConfigFingerprints{Content: "submission"} })
			first, err := mgr.Submit(SubmitRequest{Op: "bam/stats"})
			if err != nil {
				t.Fatal(err)
			}
			<-firstRunning
			second, err := mgr.Submit(SubmitRequest{Op: "bam/stats"})
			if err != nil || second.Status() != StatusQueued {
				t.Fatalf("expected queued job, got %v, %v", second, err)
			}

			entered, blocked := make(chan struct{}), make(chan struct{})
			release := sync.OnceFunc(func() { close(blocked) })
			t.Cleanup(release)
			mgr.SetConfigFingerprint(func() ConfigFingerprints {
				close(entered)
				<-blocked
				return ConfigFingerprints{Content: "start"}
			})
			finishFirst()
			select {
			case <-entered:
			case <-time.After(5 * time.Second):
				t.Fatal("queued job did not capture configuration at start")
			}

			read := make(chan error, 1)
			go func() {
				_, err := mgr.Get(first.ID())
				read <- err
			}()
			select {
			case err := <-read:
				if err != nil {
					t.Fatal(err)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("blocked config fingerprint held the manager lock during Get")
			}

			wantStatus, wantContent := StatusSucceeded, "start"
			switch action {
			case "rebind":
				mgr.SetConfigFingerprint(func() ConfigFingerprints { return ConfigFingerprints{Content: "rebound"} })
				wantContent = "rebound"
			case "cancel":
				if _, err := mgr.Cancel(second.ID(), true); err != nil {
					t.Fatal(err)
				}
				wantStatus, wantContent = StatusCancelled, ""
			case "close":
				done := make(chan error, 1)
				go func() { done <- mgr.Close(context.Background()) }()
				select {
				case err := <-done:
					if err != nil {
						t.Fatal(err)
					}
				case <-time.After(5 * time.Second):
					t.Fatal("Close waited for blocked config capture")
				}
				wantStatus, wantContent = StatusInterrupted, ""
			}
			// Cancel and Close must finish before cleanup releases the stalled read.
			if wantStatus == StatusSucceeded {
				release()
			}
			final, err := mgr.Wait(context.Background(), second.ID(), 5*time.Second)
			if err != nil || final.Status() != wantStatus || final.ConfigFingerprint() != wantContent {
				t.Fatalf("final job = %v, %v; want %s with fingerprint %q", final, err, wantStatus, wantContent)
			}
			if wantStatus != StatusSucceeded && runs.Load() != 1 {
				t.Fatal("worker ran after cancellation or shutdown during capture")
			}
			if action == "cancel" {
				mgr.SetConfigFingerprint(nil)
				next, err := mgr.Submit(SubmitRequest{Op: "bam/stats"})
				if err != nil {
					t.Fatal(err)
				}
				if got, err := mgr.Wait(context.Background(), next.ID(), 5*time.Second); err != nil || got.Status() != StatusSucceeded {
					t.Fatalf("cancelled capture did not free the only job slot: %v, %v", got, err)
				}
			}
		})
	}
}
