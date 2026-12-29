//go:build !windows

package jobs

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

// TestHelperSetsidWorkerProcess spawns a real child process in a NEW session (Setsid: true),
// matching Python's process_registry.py default start_new_session=True, writes the child PID
// to WGSE_TEST_CHILD_PID_FILE, and ignores stdin cancel until killed.
func TestHelperSetsidWorkerProcess(t *testing.T) {
	mode := os.Getenv("WGSE_TEST_SETSID_MODE")
	if mode == "" {
		return
	}
	if mode == "grandchild" {
		time.Sleep(60 * time.Second)
		os.Exit(0)
	}

	br := bufio.NewReader(os.Stdin)
	line, err := br.ReadString('\n')
	if err != nil {
		os.Exit(2)
	}
	var req WorkerRequest
	if err := json.Unmarshal([]byte(line), &req); err != nil {
		os.Exit(3)
	}

	exe, err := os.Executable()
	if err != nil {
		os.Exit(4)
	}
	child := exec.Command(exe, "-test.run=^TestHelperSetsidWorkerProcess$")
	child.Env = append(os.Environ(), "WGSE_TEST_SETSID_MODE=grandchild")
	child.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := child.Start(); err != nil {
		fmt.Fprintf(os.Stderr, "spawn setsid child: %v\n", err)
		os.Exit(5)
	}
	pidFile := os.Getenv("WGSE_TEST_CHILD_PID_FILE")
	_ = os.WriteFile(pidFile, []byte(strconv.Itoa(child.Process.Pid)), 0o600)
	fmt.Fprintln(os.Stdout, `{"event":"progress","stage":"running","message":"setsid-child-started"}`)
	time.Sleep(60 * time.Second)
	os.Exit(0)
}

// P1 #6: Forced worker termination kills real descendants running in separate sessions/process groups.
func TestExecWorkerKillStopsSeparateSessionDescendant(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	pidFile := filepath.Join(t.TempDir(), "grandchild.pid")
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:    t.TempDir(),
		CancelGrace: 100 * time.Millisecond,
		KillGrace:   150 * time.Millisecond,
		Spawner: &ExecWorkerSpawner{
			Executable: exe,
			Args:       []string{"-test.run=^TestHelperSetsidWorkerProcess$"},
			Env: append(os.Environ(),
				"WGSE_TEST_SETSID_MODE=worker",
				"WGSE_TEST_CHILD_PID_FILE="+pidFile,
			),
		},
	}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Submit(SubmitRequest{Op: "call/small", Kind: KindJob})
	if err != nil {
		t.Fatal(err)
	}
	sub, err := mgr.SubscribeJob(snap.ID(), 0)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Unsubscribe()

	// Wait until the worker reports the setsid child is running.
	waitReady := time.After(5 * time.Second)
	for {
		select {
		case ev := <-sub.Events():
			if ev.Type == "progress" && ev.Message == "setsid-child-started" {
				goto ready
			}
		case <-waitReady:
			t.Fatalf("timed out waiting for setsid child to start")
		}
	}
ready:
	rawPID, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("read child pid file: %v", err)
	}
	childPID, err := strconv.Atoi(strings.TrimSpace(string(rawPID)))
	if err != nil || childPID <= 1 || childPID > math.MaxInt32 {
		t.Fatalf("invalid child pid %q: %v", string(rawPID), err)
	}
	defer func() {
		// Cleanup safety net if test fails.
		_ = runner.SafeKillPID(childPID, syscall.SIGKILL)
	}()

	// Verify the separate-session child is genuinely alive in its own process group.
	if err := syscall.Kill(childPID, 0); err != nil {
		t.Fatalf("expected setsid child %d to be alive before cancel: %v", childPID, err)
	}

	if _, err := mgr.Cancel(snap.ID(), true); err != nil {
		t.Fatalf("Cancel: %v", err)
	}
	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait: %v", err)
	}
	if finalSnap.Status() != StatusCancelled {
		t.Fatalf("status = %s, want cancelled", finalSnap.Status())
	}

	// Verify the separate-session descendant is ALSO dead (ESRCH).
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if err := syscall.Kill(childPID, 0); errors.Is(err, syscall.ESRCH) {
			return
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("separate-session descendant PID %d survived worker termination!", childPID)
}

// P0 #3: Go owner.guard lock interoperates bidirectionally with Python's fcntl.flock on owner.guard.
func TestOwnerGuardInteroperatesWithPythonFlock(t *testing.T) {
	python, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python3 not found in PATH")
	}
	jobsDir := filepath.Join(t.TempDir(), "jobs")

	// Direction 1: Go holds owner.guard -> Python fcntl.flock(LOCK_EX|LOCK_NB) MUST fail with EAGAIN/EACCES.
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	pyCheck := exec.Command(python, "-c", `
import errno, fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EACCES):
            sys.exit(0)
        raise
    sys.exit(1)
finally:
    os.close(fd)
`, filepath.Join(jobsDir, "owner.guard"))
	if out, err := pyCheck.CombinedOutput(); err != nil {
		_ = mgr.Close(context.Background())
		t.Fatalf("Python was NOT excluded by Go owner.guard lock: err=%v out=%s", err, string(out))
	}
	_ = mgr.Close(context.Background())

	// Direction 2: Python holds owner.guard -> Go NewManager MUST be rejected until Python exits!
	holdCtx, cancelHold := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancelHold()
	pyHold := exec.CommandContext(holdCtx, python, "-c", `
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
sys.stdout.write("HELD\n")
sys.stdout.flush()
sys.stdin.read()
`, filepath.Join(jobsDir, "owner.guard"))
	pyIn, err := pyHold.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	pyOut, err := pyHold.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := pyHold.Start(); err != nil {
		t.Fatal(err)
	}
	waited := false
	t.Cleanup(func() {
		if !waited {
			_ = pyHold.Process.Kill()
			_ = pyHold.Wait()
		}
	})
	ready, err := bufio.NewReader(pyOut).ReadString('\n')
	if err != nil || strings.TrimSpace(ready) != "HELD" {
		_ = pyHold.Process.Kill()
		t.Fatalf("Python failed to hold owner.guard: ready=%q err=%v", ready, err)
	}

	if _, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir})); err == nil {
		_ = pyHold.Process.Kill()
		t.Fatalf("Go NewManager succeeded while Python held owner.guard!")
	}

	_ = pyIn.Close()
	_ = pyHold.Wait()
	waited = true

	mgr2, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatalf("Go NewManager failed after Python released owner.guard: %v", err)
	}
	_ = mgr2.Close(context.Background())
}

// P1 #9: Symlinked jobs directory and symlinked record/log entries are refused without following.
func TestJobsDirSymlinkAndEntrySymlinksRefused(t *testing.T) {
	base := t.TempDir()
	realTarget := filepath.Join(base, "real_target")
	if err := os.MkdirAll(realTarget, 0o755); err != nil {
		t.Fatal(err)
	}
	symlinkJobsDir := filepath.Join(base, "jobs_link")
	if err := os.Symlink(realTarget, symlinkJobsDir); err != nil {
		t.Fatal(err)
	}

	if _, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: symlinkJobsDir})); err == nil {
		t.Fatalf("expected NewManager to refuse symlinked jobs directory")
	}
	// Verify target permissions were NOT altered via symlink chmod.
	info, err := os.Stat(realTarget)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() == 0o700 {
		t.Fatalf("symlink target permissions were modified to 0700!")
	}

	// Symlinked log and record inside a valid jobs directory must be refused.
	jobsDir := filepath.Join(base, "real_jobs")
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{JobsDir: jobsDir}))
	if err != nil {
		t.Fatal(err)
	}
	defer mgr.Close(context.Background())

	outsideSecret := filepath.Join(base, "outside_secret.txt")
	if err := os.WriteFile(outsideSecret, []byte("TOP SECRET\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	rec := &JobRecord{
		Schema:  RecordSchema,
		ID:      "20261212-120000-sym001",
		Op:      "info/quick",
		Kind:    KindQuery,
		Params:  map[string]any{},
		Status:  StatusSucceeded,
		Created: "2026-12-12T12:00:00+00:00",
	}
	if err := mgr.History().Save(rec); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideSecret, filepath.Join(jobsDir, rec.ID+".log")); err != nil {
		t.Fatal(err)
	}
	if _, _, err := mgr.ReadLog(rec.ID, 50, 0); err == nil {
		t.Fatalf("expected ReadLog to refuse symlinked job log")
	}
	if _, _, err := mgr.OpenLogFile(rec.ID); err == nil {
		t.Fatalf("expected OpenLogFile to refuse symlinked job log")
	}
	// Symlinked .json record must be refused by ReadRecord.
	if err := os.Symlink(outsideSecret, filepath.Join(jobsDir, "20261212-120000-sym002.json")); err != nil {
		t.Fatal(err)
	}
	if _, err := ReadRecord(filepath.Join(jobsDir, "20261212-120000-sym002.json")); err == nil {
		t.Fatalf("expected ReadRecord to refuse symlinked job record")
	}
	// OpenBoundedLog must also refuse a symlinked log target.
	if _, err := OpenBoundedLog(filepath.Join(jobsDir, rec.ID+".log"), 1024); err == nil {
		t.Fatalf("expected OpenBoundedLog to refuse symlinked log target")
	}
	// Verify outside secret file is untouched.
	raw, err := os.ReadFile(outsideSecret)
	if err != nil || string(raw) != "TOP SECRET\n" {
		t.Fatalf("outside secret was modified: %q err=%v", string(raw), err)
	}
	_ = io.Discard
}

func TestWorkspaceLeasePidExistsPreservesInvalidPIDs(t *testing.T) {
	badPIDs := []int{-5, -1, 0, 1}
	if strconv.IntSize > 32 {
		for _, overflow := range []int64{math.MaxInt32 + 1, (1 << 32) - 1, (1 << 32) + 1} {
			badPIDs = append(badPIDs, int(overflow))
		}
	}
	for _, pid := range badPIDs {
		if !pidExists(pid) {
			t.Fatalf("pidExists(%d) = false, want true so invalid PIDs preserve workspace lease", pid)
		}
	}
}
