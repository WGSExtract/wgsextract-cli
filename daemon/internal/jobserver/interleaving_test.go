package jobserver

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// TestHelperPostReadyErrorServer acts as a fake job server subprocess that emits ready-json,
// serves /v1 health checks, and prints a JSON {"error": ...} diagnostic line on stdout when
// requested via /v1/emit-error so tests can deterministically prove post-ready error lines
// do not corrupt a healthy running server.
func TestHelperPostReadyErrorServer(t *testing.T) {
	if os.Getenv("GO_WANT_HELPER_POST_READY_ERROR") != "1" {
		return
	}
	var tokBytes [24]byte
	if _, err := rand.Read(tokBytes[:]); err != nil {
		fmt.Fprintf(os.Stderr, "rand failed: %v\n", err)
		os.Exit(1)
	}
	token := "post-ready-tok-" + hex.EncodeToString(tokBytes[:])
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		fmt.Fprintf(os.Stderr, "listen failed: %v\n", err)
		os.Exit(1)
	}
	port := ln.Addr().(*net.TCPAddr).Port

	mux := http.NewServeMux()
	mux.HandleFunc("/v1", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
	})
	mux.HandleFunc("/v1/emit-error", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		fmt.Println(`{"error":{"message":"late diagnostic error after ready"}}`)
		w.WriteHeader(http.StatusOK)
	})
	go func() {
		_ = (&http.Server{Handler: mux}).Serve(ln)
	}()

	ready, _ := json.Marshal(map[string]any{
		"url":   fmt.Sprintf("http://127.0.0.1:%d/v1", port),
		"token": token,
		"pid":   os.Getpid(),
	})
	fmt.Println(string(ready))
	select {}
}

func helperPostReadyErrorCommand(t *testing.T) runner.CommandSpec {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	return runner.CommandSpec{
		Executable: exe,
		Arguments:  []string{"-test.run=^TestHelperPostReadyErrorServer$"},
	}
}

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

// TestInterleavingErrorLineAfterReadyLeavesHealthyServerRunning proves that once the
// managed job server has announced readiness, a subsequent {"error": "..."} line emitted
// on stdout cannot call recordTerminalStartupFailure or corrupt the live server state.
func TestInterleavingErrorLineAfterReadyLeavesHealthyServerRunning(t *testing.T) {
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})

	refusalSeen := make(chan struct{})
	var seenOnce sync.Once

	mgr := NewManager(Options{
		Spec:           Spec{Command: helperPostReadyErrorCommand(t), StartupTimeout: 5 * time.Second},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_POST_READY_ERROR": "1",
		},
	})
	defer mgr.Close(context.Background())

	mgr.onStdoutRefusalObserved = func(string) {
		seenOnce.Do(func() { close(refusalSeen) })
	}

	addr, err := mgr.EnsureStarted(context.Background())
	if err != nil {
		t.Fatalf("EnsureStarted: %v", err)
	}

	// Trigger the healthy running server to emit {"error": ...} on stdout AFTER readiness.
	req, err := http.NewRequest(http.MethodGet, addr.URL+"/emit-error", nil)
	if err != nil {
		t.Fatalf("new emit-error request: %v", err)
	}
	req.Header.Set("Authorization", "Bearer "+addr.Token)
	resp, err := (&http.Client{Timeout: 3 * time.Second}).Do(req)
	if err != nil {
		t.Fatalf("GET /v1/emit-error: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 from /v1/emit-error, got %d", resp.StatusCode)
	}

	// Wait deterministically (with bounded fallback) until onStdout processes the post-ready error line.
	waitTimer := time.NewTimer(5 * time.Second)
	defer waitTimer.Stop()
	select {
	case <-refusalSeen:
	case <-waitTimer.C:
		t.Fatal("timed out waiting for onStdout to observe post-ready error line")
	}

	// ActiveAddress, StartupLog, LastError, and live HTTP readiness must all remain healthy.
	active := mgr.ActiveAddress()
	if active == nil || active.URL != addr.URL {
		t.Fatalf("post-ready error line corrupted ActiveAddress: got %v, want %v", active, addr)
	}
	for _, entry := range mgr.StartupLog() {
		if entry == "refused" {
			t.Fatalf("post-ready error line polluted StartupLog: %v", mgr.StartupLog())
		}
	}
	if mgr.LastError() != "" {
		t.Fatalf("post-ready error line polluted LastError: %q", mgr.LastError())
	}

	healthReq, err := http.NewRequest(http.MethodGet, addr.URL, nil)
	if err != nil {
		t.Fatalf("new health request: %v", err)
	}
	healthReq.Header.Set("Authorization", "Bearer "+addr.Token)
	healthResp, err := (&http.Client{Timeout: 3 * time.Second}).Do(healthReq)
	if err != nil {
		t.Fatalf("GET /v1 health check after post-ready error line: %v", err)
	}
	healthResp.Body.Close()
	if healthResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 health check, got %d", healthResp.StatusCode)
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
	var releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseReadAllow) }) }
	t.Cleanup(release)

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

	release()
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

// TestInterleavingStopOnlyAddrIgnoresNewGenerationAndConcurrentStopCoalesces verifies
// #2232 restart edge cases: stale-address stops leave the replacement alone, a stop
// timeout retains the live process's startup barrier, and concurrent stops coalesce.
func TestInterleavingStopOnlyAddrIgnoresNewGenerationAndConcurrentStopCoalesces(t *testing.T) {
	terminationEntered := make(chan struct{})
	releaseTermination := make(chan struct{})
	var holdTermination atomic.Bool
	var enteredOnce, releaseOnce sync.Once
	release := func() { releaseOnce.Do(func() { close(releaseTermination) }) }
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{
		TerminationGrace: 200 * time.Millisecond,
		TerminateTree: func(ctx context.Context, pid int, grace time.Duration) error {
			if holdTermination.Load() {
				enteredOnce.Do(func() { close(terminationEntered) })
				select {
				case <-releaseTermination:
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			return runner.TerminateProcessTree(ctx, pid, grace)
		},
	})

	mgr := NewManager(Options{
		Spec:           Spec{Command: helperPostReadyErrorCommand(t), StartupTimeout: 5 * time.Second},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_POST_READY_ERROR": "1",
		},
	})
	defer mgr.Close(context.Background())

	addr1, err := mgr.EnsureStarted(context.Background())
	if err != nil {
		t.Fatalf("EnsureStarted gen1: %v", err)
	}
	if err := mgr.Stop(context.Background(), addr1); err != nil {
		t.Fatalf("Stop gen1: %v", err)
	}
	addr2, err := mgr.EnsureStarted(context.Background())
	if err != nil {
		t.Fatalf("EnsureStarted gen2: %v", err)
	}
	if addr2.Token == addr1.Token {
		t.Fatalf("expected distinct gen2 token, got identical %q", addr2.Token)
	}

	// Delayed Stop(stale addr1) and Stop(gen2 URL with stale gen1 token) must both be no-ops against live gen2.
	for _, stale := range []*Address{addr1, {URL: addr2.URL, Token: addr1.Token}} {
		if err := mgr.Stop(context.Background(), stale); err != nil {
			t.Fatalf("Stop(stale %+v): %v", stale, err)
		}
		if cur := mgr.ActiveAddress(); cur == nil || cur.URL != addr2.URL || cur.Token != addr2.Token {
			t.Fatalf("stale Stop(%+v) disturbed gen2: got %v want %v", stale, cur, addr2)
		}
	}

	// Exhaust the stop wait budget while OS termination is held before touching gen2.
	// The child is still alive: a timeout must not make a replacement startable.
	defer release()
	holdTermination.Store(true)
	stopTimeout := mgr.opts.StopTimeout
	mgr.opts.StopTimeout = time.Nanosecond
	if err := mgr.Stop(context.Background(), addr2); !errors.Is(err, ErrJobServerStopping) {
		t.Fatalf("held termination must time out, got %v", err)
	}
	<-terminationEntered
	addr, startErr := mgr.EnsureStarted(context.Background())
	mgr.opts.StopTimeout = stopTimeout
	if !errors.Is(startErr, ErrJobServerStopping) || addr != nil {
		t.Fatalf("replacement started before timed-out stop confirmed exit: addr=%v err=%v", addr, startErr)
	}
	if got := pm.ActiveCount(); got != 1 {
		t.Fatalf("expected the original process to remain tracked during timed-out stop, got %d", got)
	}

	// Race 3 concurrent Stop(nil) callers on the same stopping gen2; all must succeed.
	const stoppers = 3
	start := make(chan struct{})
	errs := make([]error, stoppers)
	var wg sync.WaitGroup
	for i := range stoppers {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			errs[idx] = mgr.Stop(context.Background(), nil)
		}(i)
	}
	close(start)
	release()
	wg.Wait()

	for i, serr := range errs {
		if serr != nil {
			t.Fatalf("concurrent Stop %d failed: %v", i, serr)
		}
	}
	if cur := mgr.ActiveAddress(); cur != nil {
		t.Fatalf("expected nil ActiveAddress after concurrent Stop, got %v", cur)
	}
}
