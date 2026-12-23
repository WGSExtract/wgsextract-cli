//go:build !windows

package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func waitForDescendantPID(t *testing.T, path string, timeout time.Duration) int {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		raw, err := os.ReadFile(path)
		if err == nil && len(raw) > 0 {
			var info struct {
				DescendantPID int `json:"descendant_pid"`
			}
			if json.Unmarshal(raw, &info) == nil && info.DescendantPID > 1 {
				t.Cleanup(func() {
					_ = runner.SafeKillPID(info.DescendantPID, syscall.SIGKILL)
				})
				return info.DescendantPID
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for descendant PID in %s", path)
	return 0
}

func waitForUnixPIDDead(pid int, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		err := runner.SafeKillPID(pid, 0)
		if err != nil && !errors.Is(err, syscall.EPERM) {
			return true
		}
		time.Sleep(20 * time.Millisecond)
	}
	err := runner.SafeKillPID(pid, 0)
	return err != nil && !errors.Is(err, syscall.EPERM)
}

func TestRunHardenedPythonParentExitsEarlyDescendantHoldsPipes(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	infoPath := filepath.Join(t.TempDir(), "early-exit.json")
	t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

	// Direct parent spawns a descendant that inherits stdout & stderr for 30s,
	// writes the descendant PID, and EXITS IMMEDIATELY (well before the 350ms deadline).
	script := `import json, os, subprocess, sys
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": gc.pid}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
os._exit(0)
`
	ctx, cancel := context.WithTimeout(context.Background(), 350*time.Millisecond)
	defer cancel()

	start := time.Now()
	res, err := RunHardenedPython(ctx, PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 4096,
		MaxStderrBytes: 4096,
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	elapsed := time.Since(start)
	if elapsed > 5*time.Second {
		t.Fatalf("RunHardenedPython hung past deadline when parent exited early: %v", elapsed)
	}
	if res.TerminateErr != nil {
		t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
	}

	descPID := waitForDescendantPID(t, infoPath, 2*time.Second)
	if !waitForUnixPIDDead(descPID, 2*time.Second) {
		t.Fatalf("descendant pid %d survived deadline teardown after parent exited early", descPID)
	}
}

func TestRunHardenedPythonPipeCloseFallbackSurfacesTerminateErr(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	infoPath := filepath.Join(t.TempDir(), "fallback-err.json")
	t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

	// Direct parent exits immediately while a descendant keeps BOTH stdout and stderr open.
	// Simulated TerminateTree returns an error without killing the descendant; the local
	// pipe-close fallback MUST unblock RunHardenedPython promptly AND surface TerminateErr.
	script := `import json, os, subprocess, sys
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": gc.pid}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
os._exit(0)
`
	wantErr := errors.New("simulated tree termination failure")
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()

	start := time.Now()
	res, err := RunHardenedPython(ctx, PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 4096,
		MaxStderrBytes: 4096,
		TerminateTree: func(_ context.Context, _ int, _ time.Duration) error {
			return wantErr
		},
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	// Ensure t.Cleanup reaps the simulated survivor.
	_ = waitForDescendantPID(t, infoPath, 2*time.Second)

	if elapsed := time.Since(start); elapsed > 3*time.Second {
		t.Fatalf("bounded local pipe-close fallback failed to unblock RunHardenedPython promptly: %v", elapsed)
	}
	if !errors.Is(res.TerminateErr, wantErr) {
		t.Fatalf("expected TerminateErr wrapping %v, got %v", wantErr, res.TerminateErr)
	}
}

func TestRunHardenedPythonOversizedStdoutTerminatesDescendantOfImmediateExitParent(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	infoPath := filepath.Join(t.TempDir(), "oversized-desc.json")
	t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

	// Overflowing helper spawns a descendant whose stdio is redirected to /dev/null
	// (so stdout/stderr close immediately when parent exits), writes > MaxStdoutBytes,
	// and exits IMMEDIATELY. Synchronous tree termination MUST run BEFORE Wait() reaps
	// the parent so the descendant is never orphaned.
	script := `import json, os, subprocess, sys
gc = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": gc.pid}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
sys.stdout.write("X" * 8192)
sys.stdout.flush()
os._exit(0)
`
	res, err := RunHardenedPython(context.Background(), PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 256,
		MaxStderrBytes: 1024,
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	if !res.StdoutTruncated {
		t.Fatalf("expected StdoutTruncated=true")
	}
	if res.TerminateErr != nil {
		t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
	}

	descPID := waitForDescendantPID(t, infoPath, 2*time.Second)
	if !waitForUnixPIDDead(descPID, 2*time.Second) {
		t.Fatalf("descendant pid %d survived oversized-stdout synchronous tree termination", descPID)
	}
}

func TestHardenedPythonTerminateNeverSignalsAfterWait(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	// Stress-test concurrent Wait() vs ctx cancellation / Terminate() to verify
	// TerminateTree is NEVER called once Wait() has finished reaping the PID.
	for i := 0; i < 15; i++ {
		var (
			reaped         atomic.Bool
			signaledAfter  atomic.Bool
			termActiveMu   sync.Mutex
			termInProgress bool
		)

		ctx, cancel := context.WithCancel(context.Background())
		proc, err := StartHardenedPython(ctx, PythonLaunchOptions{
			Executable:    realPy,
			Args:          []string{"-c", "import sys; sys.stdout.write('ok\\n'); sys.stdout.flush()"},
			CaptureStdout: true,
			TerminateTree: func(termCtx context.Context, pid int, grace time.Duration) error {
				if reaped.Load() {
					signaledAfter.Store(true)
				}
				termActiveMu.Lock()
				termInProgress = true
				termActiveMu.Unlock()
				defer func() {
					termActiveMu.Lock()
					termInProgress = false
					termActiveMu.Unlock()
				}()
				return runner.TerminateProcessTree(termCtx, pid, grace)
			},
		})
		if err != nil {
			cancel()
			t.Fatalf("iter %d StartHardenedPython: %v", i, err)
		}

		// Read stdout, then race cancel() directly against Wait().
		buf := make([]byte, 32)
		_, _ = proc.Stdout().Read(buf)

		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			cancel()
			_ = proc.Terminate()
		}()
		_ = proc.Wait()
		reaped.Store(true)
		termActiveMu.Lock()
		stillTerminating := termInProgress
		termActiveMu.Unlock()
		if stillTerminating {
			t.Fatalf("iter %d: Wait() returned while TerminateTree was still active", i)
		}
		wg.Wait()
		// A late Terminate() call after Wait() must also be a complete no-op.
		_ = proc.Terminate()
		if signaledAfter.Load() {
			t.Fatalf("iter %d: TerminateTree was invoked after Wait() reaped the process", i)
		}
		if !strings.HasPrefix(string(buf), "ok") && ctx.Err() == nil {
			t.Fatalf("iter %d: unexpected stdout %q", i, string(buf))
		}
	}
}

func TestHardenedPythonCancelWorksWhenPSUnavailableAndLivenessUnknown(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	// Helper closes stdout & stderr immediately (so pipe readers hit EOF and caller
	// enters Wait() while the child is still running), writes its PID, and sleeps 30s.
	closePipesThenSleep := `import json, os, sys, time
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": os.getpid()}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
os.close(1)
os.close(2)
time.sleep(30)
`

	t.Run("ps_unavailable_on_path", func(t *testing.T) {
		infoPath := filepath.Join(t.TempDir(), "no-ps.json")
		t.Setenv("WGSE_TEST_DESC_INFO", infoPath)
		// Empty directory on PATH so `ps` cannot be found on PATH while realPy runs by absolute path.
		t.Setenv("PATH", t.TempDir())

		ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
		defer cancel()

		start := time.Now()
		res, err := RunHardenedPython(ctx, PythonRunOptions{
			Executable:     realPy,
			Args:           []string{"-c", closePipesThenSleep},
			MaxStdoutBytes: 1024,
			MaxStderrBytes: 1024,
		})
		if err != nil {
			t.Fatalf("RunHardenedPython start error: %v", err)
		}
		if elapsed := time.Since(start); elapsed > 5*time.Second {
			t.Fatalf("RunHardenedPython hung with ps unavailable on PATH: %v", elapsed)
		}
		if res.TerminateErr != nil {
			t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
		}
		childPID := waitForDescendantPID(t, infoPath, 2*time.Second)
		if !waitForUnixPIDDead(childPID, 2*time.Second) {
			t.Fatalf("child pid %d survived timeout when ps unavailable on PATH", childPID)
		}
	})

	t.Run("unknown_liveness_preserves_cancellation_and_normal_exit", func(t *testing.T) {
		origProbe := probeDirectChildLiveness
		probeDirectChildLiveness = func(int) runner.ChildLiveness {
			return runner.ChildLivenessUnknown
		}
		t.Cleanup(func() {
			probeDirectChildLiveness = origProbe
		})

		// 1. Child that closes stdout/stderr early and sleeps MUST still be killed on cancel.
		infoPath := filepath.Join(t.TempDir(), "unknown-liveness.json")
		t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

		ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
		defer cancel()

		start := time.Now()
		res, err := RunHardenedPython(ctx, PythonRunOptions{
			Executable:     realPy,
			Args:           []string{"-c", closePipesThenSleep},
			MaxStdoutBytes: 1024,
			MaxStderrBytes: 1024,
		})
		if err != nil {
			t.Fatalf("RunHardenedPython start error: %v", err)
		}
		if elapsed := time.Since(start); elapsed > 5*time.Second {
			t.Fatalf("Wait() disabled cancellation when liveness was unknown (took %v)", elapsed)
		}
		if res.TerminateErr != nil {
			t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
		}
		childPID := waitForDescendantPID(t, infoPath, 2*time.Second)
		if !waitForUnixPIDDead(childPID, 2*time.Second) {
			t.Fatalf("child pid %d survived timeout when liveness was unknown", childPID)
		}

		// 2. Normal fast-exiting child MUST still return promptly under ChildLivenessUnknown.
		normalCtx, normalCancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer normalCancel()
		okRes, err := RunHardenedPython(normalCtx, PythonRunOptions{
			Executable:     realPy,
			Args:           []string{"-c", "import sys; sys.stdout.write('done')"},
			MaxStdoutBytes: 1024,
			MaxStderrBytes: 1024,
		})
		if err != nil || okRes.WaitErr != nil || string(okRes.Stdout) != "done" {
			t.Fatalf("normal exit failed under ChildLivenessUnknown: err=%v waitErr=%v stdout=%q", err, okRes.WaitErr, string(okRes.Stdout))
		}
	})
}

func TestHardenedPythonTerminateNeverSignalsAfterWaitUnderUnknownLiveness(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	origProbe := probeDirectChildLiveness
	probeDirectChildLiveness = func(int) runner.ChildLiveness {
		return runner.ChildLivenessUnknown
	}
	t.Cleanup(func() {
		probeDirectChildLiveness = origProbe
	})

	// Race ctx cancellation / Terminate() against Wait() under ChildLivenessUnknown
	// and verify waitid(WNOWAIT) keeps the numeric PID pinned as a zombie so
	// TerminateTree NEVER overlaps reaping or runs after Wait() reaps the child.
	for i := 0; i < 15; i++ {
		var (
			reaped         atomic.Bool
			signaledAfter  atomic.Bool
			pidGoneInTerm  atomic.Bool
			termActiveMu   sync.Mutex
			termInProgress bool
		)

		ctx, cancel := context.WithCancel(context.Background())
		proc, err := StartHardenedPython(ctx, PythonLaunchOptions{
			Executable:    realPy,
			Args:          []string{"-c", "import sys; sys.stdout.write('ok\\n'); sys.stdout.flush()"},
			CaptureStdout: true,
			TerminateTree: func(termCtx context.Context, pid int, grace time.Duration) error {
				if reaped.Load() {
					signaledAfter.Store(true)
				}
				// Because cmd.Wait() must NOT reap until Terminate finishes, pid
				// must still exist in the kernel process table (running or zombie)
				// at entry to TerminateTree (kill(pid, 0) != ESRCH).
				if kerr := runner.SafeKillPID(pid, 0); errors.Is(kerr, syscall.ESRCH) {
					pidGoneInTerm.Store(true)
				}
				termActiveMu.Lock()
				termInProgress = true
				termActiveMu.Unlock()
				defer func() {
					termActiveMu.Lock()
					termInProgress = false
					termActiveMu.Unlock()
				}()
				return runner.TerminateProcessTree(termCtx, pid, grace)
			},
		})
		if err != nil {
			cancel()
			t.Fatalf("iter %d StartHardenedPython: %v", i, err)
		}

		buf := make([]byte, 32)
		_, _ = proc.Stdout().Read(buf)

		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			cancel()
			_ = proc.Terminate()
		}()
		_ = proc.Wait()
		reaped.Store(true)
		termActiveMu.Lock()
		stillTerminating := termInProgress
		termActiveMu.Unlock()
		if stillTerminating {
			t.Fatalf("iter %d: Wait() returned while TerminateTree was still active under ChildLivenessUnknown", i)
		}
		wg.Wait()
		_ = proc.Terminate()
		if signaledAfter.Load() {
			t.Fatalf("iter %d: TerminateTree was invoked after Wait() reaped the process under ChildLivenessUnknown", i)
		}
		if pidGoneInTerm.Load() {
			t.Fatalf("iter %d: direct child PID was already reaped (ESRCH) when TerminateTree ran under ChildLivenessUnknown", i)
		}
	}
}

func TestHardenedPythonWaitWithoutReapErrorFailsClosed(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found")
	}

	origProbe := probeDirectChildLiveness
	origWait := waitDirectChildWithoutReap
	probeDirectChildLiveness = func(int) runner.ChildLiveness {
		return runner.ChildLivenessUnknown
	}
	waitDirectChildWithoutReap = func(int) error {
		return errors.ErrUnsupported
	}
	t.Cleanup(func() {
		probeDirectChildLiveness = origProbe
		waitDirectChildWithoutReap = origWait
	})

	infoPath := filepath.Join(t.TempDir(), "wait-err-failclosed.json")
	t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

	// Child closes stdout & stderr immediately and sleeps 30s. Because
	// probeDirectChildLiveness returns Unknown AND waitDirectChildWithoutReap
	// returns an error, Wait() MUST fail closed by terminating the process tree
	// while p.pid is still pinned (NOT hanging for 30s on cmd.Wait()).
	script := `import json, os, time
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": os.getpid()}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
os.close(1)
os.close(2)
time.sleep(30)
`
	start := time.Now()
	res, err := RunHardenedPython(context.Background(), PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 1024,
		MaxStderrBytes: 1024,
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("Wait() hung instead of failing closed on WaitDirectChildWithoutReap error: %v", elapsed)
	}
	if res.TerminateErr != nil {
		t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
	}
	childPID := waitForDescendantPID(t, infoPath, 2*time.Second)
	if !waitForUnixPIDDead(childPID, 2*time.Second) {
		t.Fatalf("child pid %d survived WaitDirectChildWithoutReap error fail-closed teardown", childPID)
	}
}
