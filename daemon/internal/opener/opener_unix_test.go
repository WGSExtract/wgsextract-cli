//go:build !windows

package opener

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestDetachedLaunchRealProcessLifecycle(t *testing.T) {
	// 1. Immediate success (exit 0) returns promptly.
	start := time.Now()
	err := Launch(context.Background(), Command{
		Executable: "/bin/sh",
		Args:       []string{"-c", "exit 0"},
	}, Options{ImmediateFailureWindow: 2 * time.Second})
	if err != nil {
		t.Fatalf("Launch exit 0 failed: %v", err)
	}
	if elapsed := time.Since(start); elapsed > time.Second {
		t.Fatalf("exit 0 waited too long (%v)", elapsed)
	}

	// 2. Immediate non-zero exit is caught and reported.
	err = Launch(context.Background(), Command{
		Executable: "/bin/sh",
		Args:       []string{"-c", "exit 7"},
	}, Options{ImmediateFailureWindow: 500 * time.Millisecond})
	if err == nil || !strings.Contains(err.Error(), "code 7") {
		t.Fatalf("expected exit code 7 error, got %v", err)
	}

	// 3. Explorer exit code 1 is treated as success.
	err = Launch(context.Background(), Command{
		Executable: "/bin/sh",
		Args:       []string{"-c", "exit 1"},
		Explorer:   true,
	}, Options{ImmediateFailureWindow: 500 * time.Millisecond})
	if err != nil {
		t.Fatalf("expected Explorer exit 1 to succeed, got %v", err)
	}

	// 4. Long-lived detached child returns after ImmediateFailureWindow WITHOUT being killed
	// and runs in a separate session (Setsid).
	pidFile := filepath.Join(t.TempDir(), "child.pid")
	err = Launch(context.Background(), Command{
		Executable: "/bin/sh",
		Args:       []string{"-c", "echo $$ > " + pidFile + "; sleep 10"},
	}, Options{ImmediateFailureWindow: 80 * time.Millisecond})
	if err != nil {
		t.Fatalf("Launch detached long-lived child failed: %v", err)
	}

	var pid int
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		raw, rerr := os.ReadFile(pidFile)
		if rerr == nil {
			if parsed, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && parsed > 0 {
				pid = parsed
				break
			}
		}
		time.Sleep(10 * time.Millisecond)
	}
	if pid == 0 {
		t.Fatal("detached child did not write PID file")
	}
	t.Cleanup(func() {
		_ = syscall.Kill(-pid, syscall.SIGKILL)
		_ = syscall.Kill(pid, syscall.SIGKILL)
	})

	// Confirm the detached process is still alive after Launch returned.
	if err := syscall.Kill(pid, 0); err != nil {
		t.Fatalf("expected detached child pid %d to still be alive: %v", pid, err)
	}
}
