//go:build !linux && !windows

package runner

import (
	"context"
	"errors"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestTerminateProcessTreeDocumentsConservativeFallbackWhenPSCannotRun(t *testing.T) {
	// This documents a remaining limitation, not the desired cancellation result:
	// without a process table, kill(group, 0) counts our pinned zombie as alive.
	original := processStatusCommand
	missing := filepath.Join(t.TempDir(), "missing-ps")
	processStatusCommand = func(ctx context.Context, args ...string) *exec.Cmd {
		return exec.CommandContext(ctx, missing, args...)
	}
	t.Cleanup(func() { processStatusCommand = original })
	cmd := exec.Command("/bin/sleep", "30")
	if _, err := StartProcessInTree(cmd, false); err != nil {
		t.Fatal(err)
	}
	defer func() { _ = cmd.Process.Kill(); _ = cmd.Wait() }()
	pid := cmd.Process.Pid
	if got := ProbeDirectChildLiveness(pid); got != ChildLivenessUnknown {
		t.Fatalf("liveness = %v, want unknown", got)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	if err := TerminateProcessTree(ctx, pid, 50*time.Millisecond); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("termination error = %v, want conservative deadline error", err)
	}
	// Verify actual death without reaping: the timeout is not a surviving job.
	// The kill was sent; wait for the kernel to finish the exit on a busy host.
	var raw []byte
	var probeErr error
	for limit := time.Now().Add(5 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		probeCtx, probeCancel := context.WithTimeout(context.Background(), 2*time.Second)
		raw, probeErr = original(probeCtx, "-o", "stat=", "-p", strconv.Itoa(pid)).Output()
		probeCancel()
		if probeErr == nil && strings.HasPrefix(strings.TrimSpace(string(raw)), "Z") {
			break
		}
		if time.Now().After(limit) {
			t.Fatalf("child was not a pinned zombie: status=%q err=%v", raw, probeErr)
		}
	}
	if err := syscall.Kill(pid, 0); err != nil {
		t.Fatalf("PID no longer pinned: %v", err)
	}
}
