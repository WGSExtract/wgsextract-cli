package jobserver

import (
	"context"
	"errors"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// TestInterleavingRefusalBeforeFastExit deterministically forces the exact schedule where
// the child prints a refusal JSON line on stdout and exits so quickly that the supervisor
// goroutine completes handle.Wait() and confirmExit() before launch() handles <-readyCh.
// Regression for #2294: startupLog and LastError must preserve the refusal instead of
// losing it to the subsequent "exited" event.
func TestInterleavingRefusalBeforeFastExit(t *testing.T) {
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})

	mgr := NewManager(Options{
		Spec:           Spec{Command: helperJobServerCommand(t), StartupTimeout: 5 * time.Second},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_JOBSERVER": "1",
			"HELPER_MODE":              "refuse",
		},
	})
	defer mgr.Close(context.Background())

	// Force launch() to wait until the supervisor goroutine has already run handle.Wait()
	// and confirmExit() (closing run.exited and clearing m.activeRun) before calling failAndAbort.
	mgr.onBeforeHandleReady = func(run *serverRun) {
		<-run.exited
	}

	_, err := mgr.EnsureStarted(context.Background())
	if !errors.Is(err, ErrJobServerUnavailable) {
		t.Fatalf("expected ErrJobServerUnavailable, got %v", err)
	}
	if !strings.Contains(err.Error(), "refused to start") {
		t.Fatalf("expected refusal error, got %v", err)
	}

	logEntries := mgr.StartupLog()
	if !strings.Contains(strings.Join(logEntries, ","), "refused") {
		t.Fatalf("expected 'refused' in startup log even after fast exit, got %v", logEntries)
	}
	for _, entry := range logEntries {
		if entry == "exited" {
			t.Fatalf("fast exit must not overwrite refusal in startup log, got %v", logEntries)
		}
	}
	if !strings.Contains(mgr.LastError(), "refused to start") {
		t.Fatalf("expected LastError to preserve refusal reason, got %q", mgr.LastError())
	}
}

// TestInterleavingEnsureStartedCoalescesWithConcurrentStop verifies that concurrent
// EnsureStarted callers share a single startup attempt and receive a coherent error when
// Stop() interleaves while the attempt is in flight, leaving ActiveAddress() nil.
func TestInterleavingEnsureStartedCoalescesWithConcurrentStop(t *testing.T) {
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})

	mgr := NewManager(Options{
		Spec:           Spec{Command: helperJobServerCommand(t), StartupTimeout: 5 * time.Second},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_JOBSERVER": "1",
			"HELPER_MODE":              "hang",
		},
	})
	defer mgr.Close(context.Background())

	readAllowEntered := make(chan struct{})
	releaseReadAllow := make(chan struct{})
	mgr.opts.ReadAllowRemovals = func(ctx context.Context) (bool, error) {
		close(readAllowEntered)
		select {
		case <-releaseReadAllow:
		case <-ctx.Done():
			return false, ctx.Err()
		}
		return false, nil
	}

	const callers = 3
	results := make([]error, callers)
	joined := make(chan struct{}, callers-1)
	mgr.onJoinInFlightStart = func() {
		joined <- struct{}{}
	}
	var wg sync.WaitGroup

	// Caller 0 initiates startup and pauses in ReadAllowRemovals while holding m.starting.
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, results[0] = mgr.EnsureStarted(context.Background())
	}()
	<-readAllowEntered

	// Callers 1..N join the same in-flight startAttempt before Stop() interleaves.
	for i := 1; i < callers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			_, results[idx] = mgr.EnsureStarted(context.Background())
		}(i)
	}
	for i := 1; i < callers; i++ {
		<-joined
	}

	// Interleave Stop() while launch() is paused before spawning, then release ReadAllowRemovals.
	stopDone := make(chan error, 1)
	go func() {
		stopDone <- mgr.Stop(context.Background(), nil)
	}()

	// Wait deterministically until Stop() has marked activeRun.stopping = true.
	for {
		mgr.mu.Lock()
		stopping := mgr.activeRun != nil && mgr.activeRun.stopping
		mgr.mu.Unlock()
		if stopping {
			break
		}
		runtime.Gosched()
	}

	close(releaseReadAllow)
	if err := <-stopDone; err != nil {
		t.Fatalf("Stop returned unexpected error: %v", err)
	}
	wg.Wait()

	for i, err := range results {
		if !errors.Is(err, ErrJobServerStopping) {
			t.Fatalf("caller %d expected ErrJobServerStopping, got %v", i, err)
		}
	}
	if addr := mgr.ActiveAddress(); addr != nil {
		t.Fatalf("expected nil ActiveAddress after concurrent Stop, got %v", addr)
	}
}
