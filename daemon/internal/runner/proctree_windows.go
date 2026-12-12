//go:build windows

package runner

import (
	"context"
	"os/exec"
	"strconv"
	"syscall"
	"time"
)

const canConfirmTreeByLivenessPlatform = false

func configureProcessGroup(cmd *exec.Cmd, showWindow bool) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow: !showWindow,
	}
}

// IsProcessGroupAlive always returns false on Windows, where POSIX process groups do not exist.
func IsProcessGroupAlive(_ int) bool {
	return false
}

// TerminateProcessTree walks and forcibly terminates the Windows process tree using taskkill.exe.
func TerminateProcessTree(ctx context.Context, pid int, _ time.Duration) error {
	if pid <= 0 {
		return nil
	}
	killer := exec.CommandContext(ctx, "taskkill.exe", "/PID", strconv.Itoa(pid), "/T", "/F")
	killer.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	_ = killer.Run()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return nil
}

func exitSignalName(_ *exec.ExitError) string {
	return ""
}
