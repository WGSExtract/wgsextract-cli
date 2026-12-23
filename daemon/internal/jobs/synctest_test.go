package jobs

import (
	"context"
	"io"
	"path/filepath"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// TestSynctestCancelGraceEscalationToTerminateDeterministically verifies that a
// worker ignoring stdin "cancel" is allowed its full CancelGrace before the
// manager escalates to Terminate(), running in 0ms wall-clock via testing/synctest.
func TestSynctestCancelGraceEscalationToTerminateDeterministically(t *testing.T) {
	tmp := t.TempDir()
	outdir := t.TempDir()
	synctest.Test(t, func(t *testing.T) {
		workerReady := make(chan struct{})
		var terminated atomic.Bool

		spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, _ io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
				close(workerReady)
				// Ignore stdin cancel and wait strictly for forced Terminate().
				<-termCh
				terminated.Store(true)
				return CancelledExitCode, "SIGKILL"
			})
		})

		mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
			JobsDir:           filepath.Join(tmp, "jobs"),
			MaxJobs:           1,
			Spawner:           spawner,
			CancelGrace:       5 * time.Second,
			KillGrace:         1 * time.Second,
			DesktopDataDir:    filepath.Join(tmp, "desktop-data"),
			ServerActivityDir: filepath.Join(tmp, "server-activity"),
		}))
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		defer func() {
			if err := mgr.Close(context.Background()); err != nil {
				t.Errorf("mgr.Close: %v", err)
			}
		}()

		snap, err := mgr.Submit(SubmitRequest{
			Op:     "bam/stats",
			Params: map[string]any{"outdir": outdir},
		})
		if err != nil {
			t.Fatalf("Submit: %v", err)
		}
		<-workerReady

		if _, err := mgr.Cancel(snap.ID(), true); err != nil {
			t.Fatalf("Cancel: %v", err)
		}

		// Before CancelGrace elapses, Terminate() must not have fired yet.
		time.Sleep(4 * time.Second)
		synctest.Wait()
		if terminated.Load() {
			t.Fatalf("worker terminated before CancelGrace elapsed")
		}

		// Advancing past CancelGrace triggers escalation deterministically.
		time.Sleep(2 * time.Second)
		synctest.Wait()
		if !terminated.Load() {
			t.Fatalf("expected Terminate() after CancelGrace elapsed")
		}

		finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
		if err != nil {
			t.Fatalf("Wait: %v", err)
		}
		if finalSnap.Status() != StatusCancelled {
			t.Fatalf("expected StatusCancelled, got %s", finalSnap.Status())
		}
	})
}

// TestSynctestWaitTimeoutAndConcurrentCancelDeterministically verifies that
// Manager.Wait honours its timeout on the fake clock without wall-clock sleeps,
// then settles cleanly when the job is cancelled.
func TestSynctestWaitTimeoutAndConcurrentCancelDeterministically(t *testing.T) {
	tmp := t.TempDir()
	outdir := t.TempDir()
	synctest.Test(t, func(t *testing.T) {
		workerReady := make(chan struct{})
		spawner := funcSpawner(func(spec WorkerLaunchSpec) WorkerProcess {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, _ io.Writer, _ io.Writer, termCh <-chan struct{}) (int, string) {
				close(workerReady)
				<-termCh
				return CancelledExitCode, ""
			})
		})

		mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
			JobsDir:           filepath.Join(tmp, "jobs"),
			MaxJobs:           1,
			Spawner:           spawner,
			CancelGrace:       2 * time.Second,
			KillGrace:         200 * time.Millisecond,
			DesktopDataDir:    filepath.Join(tmp, "desktop-data"),
			ServerActivityDir: filepath.Join(tmp, "server-activity"),
		}))
		if err != nil {
			t.Fatalf("NewManager: %v", err)
		}
		defer func() {
			if err := mgr.Close(context.Background()); err != nil {
				t.Errorf("mgr.Close: %v", err)
			}
		}()

		snap, err := mgr.Submit(SubmitRequest{
			Op:     "bam/stats",
			Params: map[string]any{"outdir": outdir},
		})
		if err != nil {
			t.Fatalf("Submit: %v", err)
		}
		<-workerReady

		start := time.Now()
		timedOut, err := mgr.Wait(context.Background(), snap.ID(), 10*time.Second)
		if err != nil {
			t.Fatalf("Wait timeout returned error: %v", err)
		}
		if elapsed := time.Since(start); elapsed < 10*time.Second {
			t.Fatalf("Wait returned early after %v, want >= 10s fake clock", elapsed)
		}
		if timedOut.Status() != StatusRunning {
			t.Fatalf("expected StatusRunning at Wait timeout, got %s", timedOut.Status())
		}

		if _, err := mgr.Cancel(snap.ID(), true); err != nil {
			t.Fatalf("Cancel: %v", err)
		}
		finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 10*time.Second)
		if err != nil {
			t.Fatalf("Wait after cancel: %v", err)
		}
		if finalSnap.Status() != StatusCancelled {
			t.Fatalf("expected StatusCancelled, got %s", finalSnap.Status())
		}
	})
}
