//go:build !windows

package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

type spawnedTreeInfo struct {
	ChildPID      int `json:"child_pid"`
	ChildPGID     int `json:"child_pgid"`
	GrandchildPID int `json:"grandchild_pid"`
}

func waitForSpawnedTreeInfo(t *testing.T, infoPath string, timeout time.Duration) spawnedTreeInfo {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		raw, err := os.ReadFile(infoPath)
		if err == nil && len(raw) > 0 {
			var info spawnedTreeInfo
			if json.Unmarshal(raw, &info) == nil && info.ChildPID > 1 && info.GrandchildPID > 1 {
				t.Cleanup(func() {
					// Safety net so RED-phase failures never leave sleeper grandchildren behind.
					_ = runner.SafeKillPID(info.GrandchildPID, syscall.SIGKILL)
					_ = runner.SafeKillPID(info.ChildPID, syscall.SIGKILL)
				})
				return info
			}
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for spawned tree info at %s", infoPath)
	return spawnedTreeInfo{}
}

func isPIDAliveUnix(pid int) bool {
	err := runner.SafeKillPID(pid, 0)
	return err == nil || errors.Is(err, syscall.EPERM)
}

func waitForPIDGoneUnix(pid int, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if !isPIDAliveUnix(pid) {
			return true
		}
		time.Sleep(25 * time.Millisecond)
	}
	return !isPIDAliveUnix(pid)
}

func TestComparisonSlotRunCancelAndTimeoutTerminateGrandchildHoldingStdout(t *testing.T) {
	pyExec, _ := isolatedPythonExecutable(t)
	suggestScript := `import json, os, subprocess, sys, time
_ = sys.stdin.read()
# Spawn a grandchild that inherits stdout (holding the pipe open for 30s).
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
info = {
    "child_pid": os.getpid(),
    "child_pgid": os.getpgrp(),
    "grandchild_pid": gc.pid,
}
tmp = os.environ["WGSE_TEST_TREE_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(tmp, os.environ["WGSE_TEST_TREE_INFO"])
time.sleep(30)
`
	modRoot := setupMockScanModules(t, suggestScript, "")
	t.Setenv("PYTHONPATH", modRoot)

	for _, mode := range []string{"cancel", "timeout"} {
		t.Run(mode, func(t *testing.T) {
			infoPath := filepath.Join(t.TempDir(), "tree-info.json")
			t.Setenv("WGSE_TEST_TREE_INFO", infoPath)

			cs := newComparisonSlot()
			if mode == "timeout" {
				cs.timeLimit = 400 * time.Millisecond
			}
			const compID = "22222222-2222-4222-8222-222222222222"

			type runRes struct {
				report map[string]any
				herr   *auth.HTTPError
			}
			doneCh := make(chan runRes, 1)
			go func() {
				rep, herr := cs.Run(context.Background(), pyExec, []byte(`{"root":"r","path":"a.vcf"}`), compID)
				doneCh <- runRes{report: rep, herr: herr}
			}()

			info := waitForSpawnedTreeInfo(t, infoPath, 5*time.Second)
			if info.ChildPGID != info.ChildPID {
				t.Errorf("expected child isolated in its own process group (pgid==pid), got pid=%d pgid=%d", info.ChildPID, info.ChildPGID)
			}

			if mode == "cancel" {
				cs.Cancel(compID)
			}

			select {
			case res := <-doneCh:
				if res.herr != nil {
					t.Fatalf("unexpected HTTPError on %s: %+v", mode, res.herr)
				}
				wantReason := "cancelled"
				if mode == "timeout" {
					wantReason = "time_limit"
				}
				if res.report["reason"] != wantReason {
					t.Fatalf("got reason=%v, want %q (report=%+v)", res.report["reason"], wantReason, res.report)
				}
			case <-time.After(5 * time.Second):
				t.Fatalf("comparisonSlot.Run hung after %s (grandchild %d still holding stdout open)", mode, info.GrandchildPID)
			}

			if !waitForPIDGoneUnix(info.ChildPID, 2*time.Second) {
				t.Fatalf("child pid %d still alive after %s", info.ChildPID, mode)
			}
			if !waitForPIDGoneUnix(info.GrandchildPID, 2*time.Second) {
				t.Fatalf("grandchild pid %d still alive after %s", info.GrandchildPID, mode)
			}
		})
	}
}

func TestDeepScanSubprocessCancelAndTimeoutTerminateGrandchildHoldingStdout(t *testing.T) {
	pyExec, _ := isolatedPythonExecutable(t)
	planHelperScript := `import json, os, subprocess, sys, time
_ = sys.stdin.readline()
# Spawn a grandchild that inherits stdout (holding the pipe open for 30s).
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
info = {
    "child_pid": os.getpid(),
    "child_pgid": os.getpgrp(),
    "grandchild_pid": gc.pid,
}
tmp = os.environ["WGSE_TEST_TREE_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(tmp, os.environ["WGSE_TEST_TREE_INFO"])
sys.stdout.write(json.dumps({"event": "progress", "progress": {"folders": 1, "entries": 0, "files": 0}}) + "\n")
sys.stdout.flush()
time.sleep(30)
`
	modRoot := setupMockScanModules(t, "", planHelperScript)
	t.Setenv("PYTHONPATH", modRoot)

	for _, mode := range []string{"cancel", "timeout"} {
		t.Run(mode, func(t *testing.T) {
			infoPath := filepath.Join(t.TempDir(), "tree-info.json")
			t.Setenv("WGSE_TEST_TREE_INFO", infoPath)

			var (
				ctx    context.Context
				cancel context.CancelFunc
			)
			if mode == "timeout" {
				ctx, cancel = context.WithTimeout(context.Background(), 400*time.Millisecond)
			} else {
				ctx, cancel = context.WithCancel(context.Background())
			}
			defer cancel()

			type scanRes struct {
				cancelled bool
				err       *ErrorDetail
			}
			doneCh := make(chan scanRes, 1)
			go func() {
				_, _, cancelled, errPayload := runDeepScanSubprocess(
					ctx, pyExec, jobs.LibraryScanRequest{Path: "hang"}, make(chan struct{}), nil,
				)
				doneCh <- scanRes{cancelled: cancelled, err: errPayload}
			}()

			info := waitForSpawnedTreeInfo(t, infoPath, 5*time.Second)
			if info.ChildPGID != info.ChildPID {
				t.Errorf("expected deep scan child isolated in its own process group (pgid==pid), got pid=%d pgid=%d", info.ChildPID, info.ChildPGID)
			}

			if mode == "cancel" {
				cancel()
			}

			select {
			case <-doneCh:
			case <-time.After(5 * time.Second):
				t.Fatalf("runDeepScanSubprocess hung after %s (grandchild %d still holding stdout open)", mode, info.GrandchildPID)
			}

			if !waitForPIDGoneUnix(info.ChildPID, 2*time.Second) {
				t.Fatalf("deep scan child pid %d still alive after %s", info.ChildPID, mode)
			}
			if !waitForPIDGoneUnix(info.GrandchildPID, 2*time.Second) {
				t.Fatalf("deep scan grandchild pid %d still alive after %s", info.GrandchildPID, mode)
			}
		})
	}
}

func TestProbePythonImportsTerminatesGrandchildOnTimeout(t *testing.T) {
	realPy, _ := isolatedPythonExecutable(t)
	infoPath := filepath.Join(t.TempDir(), "probe-tree-info.json")
	t.Setenv("WGSE_TEST_TREE_INFO", infoPath)

	// Fake python executable that ignores "-c import wgsextract_cli", spawns a
	// grandchild holding stdout open, records PIDs/PGID, and sleeps.
	// Use a /bin/sh wrapper invoking realPy so long temp paths never hit Linux's
	// 127-byte shebang limit.
	tmpDir := t.TempDir()
	pyScriptPath := filepath.Join(tmpDir, "probe_hang.py")
	pyScript := `import json, os, subprocess, sys, time
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
info = {
    "child_pid": os.getpid(),
    "child_pgid": os.getpgrp(),
    "grandchild_pid": gc.pid,
}
tmp = os.environ["WGSE_TEST_TREE_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(tmp, os.environ["WGSE_TEST_TREE_INFO"])
time.sleep(30)
`
	if err := os.WriteFile(pyScriptPath, []byte(pyScript), 0o644); err != nil {
		t.Fatalf("write probe_hang.py: %v", err)
	}
	fakePy := filepath.Join(tmpDir, "python")
	wrapper := fmt.Sprintf("#!/bin/sh\nexec %q %q\n", realPy, pyScriptPath)
	if err := os.WriteFile(fakePy, []byte(wrapper), 0o755); err != nil {
		t.Fatalf("write fakePy: %v", err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       t.TempDir(),
		PythonExecutable: fakePy,
		ListenPort:       48202,
	})

	probeCtx, cancel := context.WithCancel(context.Background())
	defer cancel()

	doneCh := make(chan bool, 1)
	go func() {
		doneCh <- srv.probePythonImportsWgsextract(probeCtx, fakePy)
	}()

	info := waitForSpawnedTreeInfo(t, infoPath, 5*time.Second)
	if info.ChildPGID != info.ChildPID {
		t.Errorf("expected probe child isolated in its own process group (pgid==pid), got pid=%d pgid=%d", info.ChildPID, info.ChildPGID)
	}

	// Arm the timeout only after the tree exists: slow Python startup must not
	// consume the interval meant to exercise grandchild termination.
	timeoutCtx, timeoutCancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
	defer timeoutCancel()
	stopTimeout := context.AfterFunc(timeoutCtx, cancel)
	defer stopTimeout()

	select {
	case ok := <-doneCh:
		if ok {
			t.Fatalf("expected timed-out import probe to return false")
		}
		if !errors.Is(timeoutCtx.Err(), context.DeadlineExceeded) {
			t.Fatalf("probe returned before the post-readiness timeout: %v", timeoutCtx.Err())
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("probePythonImportsWgsextract hung after timeout (grandchild %d still alive)", info.GrandchildPID)
	}

	if !waitForPIDGoneUnix(info.ChildPID, 2*time.Second) {
		t.Fatalf("probe child pid %d still alive after timeout", info.ChildPID)
	}
	if !waitForPIDGoneUnix(info.GrandchildPID, 2*time.Second) {
		t.Fatalf("probe grandchild pid %d still alive after timeout", info.GrandchildPID)
	}
}

func TestDeepScanSubprocessCancelChWithFullStdinPipeDoesNotBlock(t *testing.T) {
	pyExec, _ := isolatedPythonExecutable(t)
	infoPath := filepath.Join(t.TempDir(), "full-stdin-tree.json")
	t.Setenv("WGSE_TEST_TREE_INFO", infoPath)

	// Helper intentionally NEVER reads stdin (leaving the >256 KiB request blocked
	// on a full OS pipe buffer), spawns a grandchild holding stdout open, and sleeps.
	planHelperScript := `import json, os, subprocess, sys, time
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
info = {
    "child_pid": os.getpid(),
    "child_pgid": os.getpgrp(),
    "grandchild_pid": gc.pid,
}
tmp = os.environ["WGSE_TEST_TREE_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(tmp, os.environ["WGSE_TEST_TREE_INFO"])
time.sleep(30)
`
	modRoot := setupMockScanModules(t, "", planHelperScript)
	t.Setenv("PYTHONPATH", modRoot)

	// Build a scan request larger than the OS pipe buffer (256 KiB > 64 KiB Linux / 16 KiB macOS).
	oversizedReq := jobs.LibraryScanRequest{
		Path: strings.Repeat("a", 256*1024),
	}
	cancelCh := make(chan struct{})

	type scanRes struct {
		cancelled bool
		err       *ErrorDetail
	}
	doneCh := make(chan scanRes, 1)
	go func() {
		_, _, cancelled, errPayload := runDeepScanSubprocess(
			context.Background(), pyExec, oversizedReq, cancelCh, nil,
		)
		doneCh <- scanRes{cancelled: cancelled, err: errPayload}
	}()

	info := waitForSpawnedTreeInfo(t, infoPath, 5*time.Second)

	// Close the real cancelCh while stdin.Write is blocked on the full pipe buffer.
	// The pre-armed cancelCh watcher + 3s fallback timer must still tear down the
	// entire process tree cleanly instead of deadlocking.
	close(cancelCh)

	select {
	case res := <-doneCh:
		if !res.cancelled {
			t.Fatalf("expected cancelled=true after cancelCh teardown, got cancelled=%v err=%v", res.cancelled, res.err)
		}
	case <-time.After(7 * time.Second):
		t.Fatalf("runDeepScanSubprocess deadlocked on full stdin pipe after cancelCh closed")
	}

	if !waitForPIDGoneUnix(info.ChildPID, 2*time.Second) {
		t.Fatalf("child pid %d still alive after cancelCh teardown on full stdin pipe", info.ChildPID)
	}
	if !waitForPIDGoneUnix(info.GrandchildPID, 2*time.Second) {
		t.Fatalf("grandchild pid %d still alive after cancelCh teardown on full stdin pipe", info.GrandchildPID)
	}
}

func TestDeepScanSubprocessStdinWriteErrorCancelsHelperHoldingStdout(t *testing.T) {
	pyExec, _ := isolatedPythonExecutable(t)
	oversizedReq := jobs.LibraryScanRequest{
		Path: strings.Repeat("b", 256*1024),
	}

	t.Run("held_stdout", func(t *testing.T) {
		infoPath := filepath.Join(t.TempDir(), "stdin-close-tree.json")
		t.Setenv("WGSE_TEST_TREE_INFO", infoPath)

		// Helper closes stdin (fd 0) immediately while keeping stdout open and
		// spawning a grandchild holding stdout open for 30s. Because the scan request
		// exceeds the OS pipe buffer, stdin.Write gets EPIPE and MUST cancel the
		// subprocess immediately instead of hanging on scanner.Scan().
		planHelperScript := `import json, os, subprocess, sys, time
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.DEVNULL)
info = {
    "child_pid": os.getpid(),
    "child_pgid": os.getpgrp(),
    "grandchild_pid": gc.pid,
}
tmp = os.environ["WGSE_TEST_TREE_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(tmp, os.environ["WGSE_TEST_TREE_INFO"])
os.close(0)
time.sleep(30)
`
		modRoot := setupMockScanModules(t, "", planHelperScript)
		t.Setenv("PYTHONPATH", modRoot)

		type scanRes struct {
			plan      *jobs.LibraryScanPlan
			cancelled bool
			err       *ErrorDetail
		}
		doneCh := make(chan scanRes, 1)
		go func() {
			plan, _, cancelled, errPayload := runDeepScanSubprocess(
				context.Background(), pyExec, oversizedReq, make(chan struct{}), nil,
			)
			doneCh <- scanRes{plan: plan, cancelled: cancelled, err: errPayload}
		}()

		info := waitForSpawnedTreeInfo(t, infoPath, 5*time.Second)

		select {
		case res := <-doneCh:
			if res.cancelled || res.plan != nil {
				t.Fatalf("expected error (cancelled=false, plan=nil) on stdin write failure, got cancelled=%v plan=%v", res.cancelled, res.plan)
			}
			if res.err == nil || res.err.Code != "internal" {
				t.Fatalf("expected internal error payload on stdin write failure, got %+v", res.err)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("runDeepScanSubprocess hung after helper closed stdin while holding stdout open")
		}

		if !waitForPIDGoneUnix(info.ChildPID, 2*time.Second) {
			t.Fatalf("child pid %d still alive after stdin write failure cancellation", info.ChildPID)
		}
		if !waitForPIDGoneUnix(info.GrandchildPID, 2*time.Second) {
			t.Fatalf("grandchild pid %d still alive after stdin write failure cancellation", info.GrandchildPID)
		}
	})

	t.Run("done_without_reading_full_request", func(t *testing.T) {
		// Helper flushes a complete terminal "done" event (with distinct progress)
		// and closes stdout FIRST without reading the >256 KiB request from stdin.
		// Even though the scanner observes the terminal "done" event and its progress,
		// runDeepScanSubprocess MUST reject the plan because stdinWriteErr != nil.
		planHelperScript := `import json, os, sys
sys.stdout.write(json.dumps({
    "event": "done",
    "plan": {"schema": "wgsextract.mygenomes-plan/1", "scanned": [], "layout": "auto", "origin_mode": "auto", "depth": "deep", "entries": [], "singlets": []},
    "progress": {"folders": 7, "entries": 3, "files": 9},
}) + "\n")
sys.stdout.flush()
os.close(1)
`
		modRoot := setupMockScanModules(t, "", planHelperScript)
		t.Setenv("PYTHONPATH", modRoot)

		plan, prog, cancelled, errPayload := runDeepScanSubprocess(
			context.Background(), pyExec, oversizedReq, make(chan struct{}), nil,
		)
		if cancelled {
			t.Fatalf("expected error (cancelled=false) when stdin write failed before done, got cancelled=true")
		}
		if prog == nil || *prog != (jobs.LibraryScanProgress{Folders: 7, Entries: 3, Files: 9}) {
			t.Fatalf("expected returned progress from terminal done event, got prog=%+v", prog)
		}
		if plan != nil {
			t.Fatalf("expected plan rejected when stdin write failed despite done event, got plan=%+v", plan)
		}
		if errPayload == nil || errPayload.Code != "internal" {
			t.Fatalf("expected internal error payload when stdin write failed despite done event, got %+v", errPayload)
		}
	})
}

func TestProbePythonImportsTimedOutSigtermExitZeroNotCachedPositive(t *testing.T) {
	realPy, _ := isolatedPythonExecutable(t)
	tmpDir := t.TempDir()
	readyPath := filepath.Join(tmpDir, "sigterm-ready")
	caughtPath := filepath.Join(tmpDir, "sigterm-caught")
	t.Setenv("WGSE_TEST_SIGTERM_READY", readyPath)
	t.Setenv("WGSE_TEST_SIGTERM_CAUGHT", caughtPath)

	pyScriptPath := filepath.Join(tmpDir, "trap_sigterm_exit0.py")
	pyScript := `import os, signal, sys, time
def handle_term(_signum, _frame):
    with open(os.environ["WGSE_TEST_SIGTERM_CAUGHT"], "w", encoding="utf-8") as fh:
        fh.write("caught\n")
    sys.exit(0)
signal.signal(signal.SIGTERM, handle_term)
with open(os.environ["WGSE_TEST_SIGTERM_READY"], "w", encoding="utf-8") as fh:
    fh.write("ready\n")
time.sleep(30)
`
	if err := os.WriteFile(pyScriptPath, []byte(pyScript), 0o644); err != nil {
		t.Fatalf("write trap_sigterm_exit0.py: %v", err)
	}
	fakePy := filepath.Join(tmpDir, "python")
	wrapper := fmt.Sprintf("#!/bin/sh\nexec %q %q\n", realPy, pyScriptPath)
	if err := os.WriteFile(fakePy, []byte(wrapper), 0o755); err != nil {
		t.Fatalf("write fakePy: %v", err)
	}

	srv := newBundleAssetTestServer(t, Config{
		BundleRoot:       t.TempDir(),
		PythonExecutable: fakePy,
		ListenPort:       48203,
	})

	// Shorten ONLY the internal probeCtx timeout while passing a LIVE caller
	// context (context.Background()) so caller ctx.Err() remains nil.
	origTimeout := cliRuntimeProbeTimeout
	cliRuntimeProbeTimeout = 400 * time.Millisecond
	t.Cleanup(func() {
		cliRuntimeProbeTimeout = origTimeout
	})

	// Helper arms its SIGTERM handler, catches SIGTERM on internal probeCtx expiry,
	// and exits 0; probePythonImportsWgsextract MUST return false and MUST NOT cache
	// a positive probe result.
	if srv.probePythonImportsWgsextract(context.Background(), fakePy) {
		t.Fatalf("timed-out import probe that trapped SIGTERM and exited 0 unexpectedly returned true")
	}
	if _, err := os.Stat(readyPath); err != nil {
		t.Fatalf("helper never armed its SIGTERM handler before timeout: %v", err)
	}
	if _, err := os.Stat(caughtPath); err != nil {
		t.Fatalf("helper did not catch SIGTERM and exit 0 (timeout fired too early?): %v", err)
	}

	// Replace fakePy with an unconditional failure WITHOUT invalidating the cache.
	// If the timed-out probe had been cached as positive, this call would wrongly return true.
	if err := os.WriteFile(fakePy, []byte("#!/bin/sh\nexit 1\n"), 0o755); err != nil {
		t.Fatalf("rewrite fakePy to fail: %v", err)
	}
	if srv.probePythonImportsWgsextract(context.Background(), fakePy) {
		t.Fatalf("timed-out SIGTERM-exit-0 probe was wrongly cached as positive")
	}
}
