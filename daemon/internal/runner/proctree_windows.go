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

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/winjob"
)

const (
	canConfirmTreeByLivenessPlatform = false
	winSynchronize                   = 0x00100000
	winErrorInvalidParameter         = syscall.Errno(87)
)

// ChildLiveness reports whether a direct child process is running, exited,
// or indeterminate.
type ChildLiveness int

const (
	ChildLivenessUnknown ChildLiveness = iota
	ChildLivenessRunning
	ChildLivenessExited
)

type ProcessTreeHandle = winjob.ProcessTreeHandle

func StartProcessInTree(cmd *exec.Cmd, showWindow bool) (*ProcessTreeHandle, error) {
	return winjob.StartProcessInTree(cmd, showWindow)
}

// ProbeDirectChildLiveness checks whether pid is running, exited, or unknown on
// Windows using WaitForSingleObject(handle, 0) rather than GetExitCodeProcess
// (which misclassifies a real exit code of 259 / STILL_ACTIVE as still running).
func ProbeDirectChildLiveness(pid int) ChildLiveness {
	if pid <= 1 || pid > math.MaxInt32 {
		return ChildLivenessExited
	}
	h, err := syscall.OpenProcess(winSynchronize, false, uint32(pid))
	if err != nil {
		if errors.Is(err, winErrorInvalidParameter) {
			return ChildLivenessExited
		}
		return ChildLivenessUnknown
	}
	defer syscall.CloseHandle(h)
	event, werr := syscall.WaitForSingleObject(h, 0)
	if werr != nil {
		return ChildLivenessUnknown
	}
	switch event {
	case syscall.WAIT_TIMEOUT:
		return ChildLivenessRunning
	case syscall.WAIT_OBJECT_0:
		return ChildLivenessExited
	default:
		return ChildLivenessUnknown
	}
}

// WaitDirectChildWithoutReap blocks until pid exits without closing Go's owned
// process handle (so the PID stays pinned until cmd.Wait reaps it).
func WaitDirectChildWithoutReap(pid int) error {
	if pid <= 1 || pid > math.MaxInt32 {
		return nil
	}
	h, err := syscall.OpenProcess(winSynchronize, false, uint32(pid))
	if err != nil {
		if errors.Is(err, winErrorInvalidParameter) {
			return nil
		}
		return err
	}
	defer syscall.CloseHandle(h)
	_, err = syscall.WaitForSingleObject(h, syscall.INFINITE)
	return err
}

// IsDirectChildRunning reports whether pid is still actively running on Windows.
func IsDirectChildRunning(pid int) bool {
	return ProbeDirectChildLiveness(pid) == ChildLivenessRunning
}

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
	return ProbeDirectChildLiveness(pid) != ChildLivenessExited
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
