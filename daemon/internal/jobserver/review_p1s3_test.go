package jobserver

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

func TestHelperJobServerP1S3Process(t *testing.T) {
	if os.Getenv("GO_WANT_HELPER_P1S3") != "1" {
		return
	}
	mode := os.Getenv("P1S3_MODE")
	switch mode {
	case "fast-exit-leak":
		// Print a ready line with a child-generated token, write an unlabelled copy of that
		// exact token to stderr, and immediately exit non-zero before readiness probe succeeds.
		tok := "unlabelled_fastexit_secret_987654321"
		fmt.Printf(`{"url":"http://127.0.0.1:1/v1","token":%q,"pid":%d}`+"\n", tok, os.Getpid())
		fmt.Fprintf(os.Stderr, "fatal crash near %s during bootstrap\n", tok)
		os.Exit(1)

	case "slow-start":
		// Wait briefly before becoming ready so Stop() can race against startup.
		time.Sleep(400 * time.Millisecond)
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			os.Exit(2)
		}
		port := ln.Addr().(*net.TCPAddr).Port
		tok := "slow-start-token-000111222"
		mux := http.NewServeMux()
		mux.HandleFunc("/v1", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true}`))
		})
		srv := &http.Server{Handler: mux}
		go func() { _ = srv.Serve(ln) }()
		_ = json.NewEncoder(os.Stdout).Encode(map[string]any{
			"url":   fmt.Sprintf("http://127.0.0.1:%d/v1", port),
			"token": tok,
			"pid":   os.Getpid(),
		})
		time.Sleep(10 * time.Second)
		os.Exit(0)

	case "crash-after-ready":
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			os.Exit(2)
		}
		port := ln.Addr().(*net.TCPAddr).Port
		tok := "crash-after-ready-token-555"
		mux := http.NewServeMux()
		mux.HandleFunc("/v1", func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true}`))
		})
		srv := &http.Server{Handler: mux}
		go func() { _ = srv.Serve(ln) }()
		_ = json.NewEncoder(os.Stdout).Encode(map[string]any{
			"url":   fmt.Sprintf("http://127.0.0.1:%d/v1", port),
			"token": tok,
			"pid":   os.Getpid(),
		})
		time.Sleep(200 * time.Millisecond)
		_ = srv.Close()
		os.Exit(1)
	}
}

func TestFastExitAfterReadyLineScrubsUnlabelledToken(t *testing.T) {
	t.Parallel()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})
	mgr := NewManager(Options{
		Spec: Spec{
			Command: runner.CommandSpec{
				Executable: exe,
				Arguments:  []string{"-test.run=TestHelperJobServerP1S3Process"},
			},
			StartupTimeout: 5 * time.Second,
		},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_P1S3": "1",
			"P1S3_MODE":           "fast-exit-leak",
		},
	})
	defer mgr.Close(context.Background())

	_, err = mgr.EnsureStarted(context.Background())
	if err == nil {
		t.Fatal("expected EnsureStarted to fail on fast-exiting child")
	}

	const rawSecret = "unlabelled_fastexit_secret_987654321"
	if strings.Contains(err.Error(), rawSecret) {
		t.Fatalf("error leaked unlabelled ready token: %v", err)
	}
	if strings.Contains(mgr.LastError(), rawSecret) {
		t.Fatalf("LastError leaked unlabelled ready token: %s", mgr.LastError())
	}
	// Wait for exit goroutine to settle stderr diagnostics.
	stderrDeadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(stderrDeadline) && !strings.Contains(mgr.RedactedStderr(), redactedToken) {
		time.Sleep(2 * time.Millisecond)
	}
	stderr := mgr.RedactedStderr()
	if strings.Contains(stderr, rawSecret) {
		t.Fatalf("RedactedStderr leaked unlabelled ready token: %s", stderr)
	}
	if !strings.Contains(stderr, redactedToken) {
		t.Fatalf("expected [REDACTED] in RedactedStderr, got: %q", stderr)
	}
}

func TestStopCancelsInFlightStartAndWaitersGetAttemptResult(t *testing.T) {
	t.Parallel()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{
		TerminationGrace: 200 * time.Millisecond,
	})
	mgr := NewManager(Options{
		Spec: Spec{
			Command: runner.CommandSpec{
				Executable: exe,
				Arguments:  []string{"-test.run=TestHelperJobServerP1S3Process"},
			},
			StartupTimeout: 5 * time.Second,
		},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ProbeReadiness: true,
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_P1S3": "1",
			"P1S3_MODE":           "slow-start",
		},
	})
	defer mgr.Close(context.Background())

	const callers = 3
	joined := make(chan struct{}, callers-1)
	mgr.onJoinInFlightStart = func() {
		joined <- struct{}{}
	}

	var wg sync.WaitGroup
	errs := make([]error, callers)
	addrs := make([]*Address, callers)
	for i := 0; i < callers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			addrs[idx], errs[idx] = mgr.EnsureStarted(context.Background())
		}(i)
	}

	// Wait until both non-starter waiters have joined the in-flight startAttempt
	// AND the startup child is actually active, then Stop().
	startDeadline := time.Now().Add(3 * time.Second)
	for i := 0; i < callers-1; i++ {
		remaining := time.Until(startDeadline)
		if remaining <= 0 {
			t.Fatalf("timed out waiting for waiter %d to join in-flight start", i+1)
		}
		timer := time.NewTimer(remaining)
		select {
		case <-joined:
			timer.Stop()
		case <-timer.C:
			t.Fatalf("timed out waiting for waiter %d to join in-flight start", i+1)
		}
	}
	for time.Now().Before(startDeadline) && pm.ActiveCount() == 0 {
		time.Sleep(2 * time.Millisecond)
	}
	if pm.ActiveCount() == 0 {
		t.Fatal("timed out waiting for in-flight startup child to spawn")
	}
	if err := mgr.Stop(context.Background(), nil); err != nil {
		t.Fatalf("Stop during in-flight start returned error: %v", err)
	}

	wg.Wait()
	for i := 0; i < callers; i++ {
		if addrs[i] != nil || errs[i] == nil {
			t.Fatalf("waiter %d expected error after Stop during start, got addr=%v err=%v", i, addrs[i], errs[i])
		}
	}
	if mgr.ActiveAddress() != nil {
		t.Fatalf("expected ActiveAddress() == nil after Stop during start, got %v", mgr.ActiveAddress())
	}
	if pm.ActiveCount() != 0 {
		t.Fatalf("expected 0 active processes after Stop during start, got %d", pm.ActiveCount())
	}
}

func TestOnExitCallbackFiresOnCrash(t *testing.T) {
	t.Parallel()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	exitedCh := make(chan *Address, 1)
	pm := runner.NewProcessManager(runner.ProcessManagerOptions{})
	mgr := NewManager(Options{
		Spec: Spec{
			Command: runner.CommandSpec{
				Executable: exe,
				Arguments:  []string{"-test.run=TestHelperJobServerP1S3Process"},
			},
			StartupTimeout: 5 * time.Second,
		},
		BundleRoot:     t.TempDir(),
		ProcessManager: pm,
		ProbeReadiness: true,
		OnExit: func(addr *Address) {
			select {
			case exitedCh <- addr:
			default:
			}
		},
		ExtraEnv: map[string]string{
			"GO_WANT_HELPER_P1S3": "1",
			"P1S3_MODE":           "crash-after-ready",
		},
	})
	defer mgr.Close(context.Background())

	addr, err := mgr.EnsureStarted(context.Background())
	if err != nil {
		t.Fatalf("EnsureStarted: %v", err)
	}
	select {
	case exited := <-exitedCh:
		if exited == nil || exited.Token != addr.Token || exited.BaseURL.String() != addr.BaseURL.String() {
			t.Fatalf("OnExit got %v, want matching addr %v", exited, addr)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for OnExit callback after crash")
	}
	if mgr.ActiveAddress() != nil {
		t.Fatalf("expected ActiveAddress() == nil after crash")
	}
}
