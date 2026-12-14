//go:build windows

package runner

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	canConfirmTreeByLivenessPlatform = false
	winProcessQueryLimitedInfo       = 0x1000
	winStillActive                   = 259
)

// ConfigureProcessGroup configures Windows process-creation attributes for managed children.
func ConfigureProcessGroup(cmd *exec.Cmd, showWindow bool) {
	configureProcessGroup(cmd, showWindow)
}

// ExitSignalName returns the terminating signal name for an ExitError (empty on Windows).
func ExitSignalName(ps *exec.ExitError) string {
	return exitSignalName(ps)
}

func configureProcessGroup(cmd *exec.Cmd, showWindow bool) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow: !showWindow,
	}
}

// IsProcessGroupAlive always returns false on Windows, where POSIX process groups do not exist.
func IsProcessGroupAlive(_ int) bool {
	return false
}

func isWindowsProcessAlive(pid int) bool {
	if pid <= 0 {
		return false
	}
	h, err := syscall.OpenProcess(winProcessQueryLimitedInfo, false, uint32(pid))
	if err != nil {
		// ACCESS_DENIED indicates the process exists; ERROR_INVALID_PARAMETER indicates it does not.
		return errors.Is(err, syscall.ERROR_ACCESS_DENIED)
	}
	defer syscall.CloseHandle(h)
	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err != nil {
		return true
	}
	return code == winStillActive
}

// TerminateProcessTree walks and forcibly terminates the Windows process tree using taskkill.exe,
// propagating failures when taskkill fails to kill the process tree.
func TerminateProcessTree(ctx context.Context, pid int, _ time.Duration) error {
	if pid <= 1 || pid > math.MaxInt32 {
		return fmt.Errorf("refusing to terminate invalid pid %d: %w", pid, syscall.EINVAL)
	}
	killer := exec.CommandContext(ctx, "taskkill.exe", "/PID", strconv.Itoa(pid), "/T", "/F")
	killer.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := killer.CombinedOutput()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) && exitErr.ExitCode() == 128 && !isWindowsProcessAlive(pid) {
			return nil
		}
		detail := strings.TrimSpace(string(out))
		if detail != "" {
			return fmt.Errorf("taskkill /PID %d /T /F failed: %w: %s", pid, err, detail)
		}
		return fmt.Errorf("taskkill /PID %d /T /F failed: %w", pid, err)
	}
	return nil
}

func exitSignalName(_ *exec.ExitError) string {
	return ""
}
