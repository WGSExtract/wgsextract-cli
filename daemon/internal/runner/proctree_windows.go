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
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	canConfirmTreeByLivenessPlatform  = false
	winProcessQueryLimitedInfo        = 0x1000
	winProcessSetQuota                = 0x0100
	winProcessTerminate               = 0x0001
	winStillActive                     = 259
	winJobObjectExtendedLimitInfoClass = 9
	winJobObjectLimitKillOnJobClose    = 0x00002000
)

var (
	modKernel32ProcTree         = syscall.NewLazyDLL("kernel32.dll")
	procCreateJobObjectW        = modKernel32ProcTree.NewProc("CreateJobObjectW")
	procSetInformationJobObject = modKernel32ProcTree.NewProc("SetInformationJobObject")
	procAssignProcessToJobObj   = modKernel32ProcTree.NewProc("AssignProcessToJobObject")
	procTerminateJobObject      = modKernel32ProcTree.NewProc("TerminateJobObject")
)

type winIOCounters struct {
	ReadOperationCount  uint64
	WriteOperationCount uint64
	OtherOperationCount uint64
	ReadTransferCount   uint64
	WriteTransferCount  uint64
	OtherTransferCount  uint64
}

type winJobObjectBasicLimitInfo struct {
	PerProcessUserTimeLimit int64
	PerJobUserTimeLimit     int64
	LimitFlags              uint32
	MinimumWorkingSetSize   uintptr
	MaximumWorkingSetSize   uintptr
	ActiveProcessLimit      uint32
	Affinity                uintptr
	PriorityClass           uint32
	SchedulingClass         uint32
}

type winJobObjectExtendedLimitInfo struct {
	BasicLimitInformation winJobObjectBasicLimitInfo
	IoInfo                winIOCounters
	ProcessMemoryLimit    uintptr
	JobMemoryLimit        uintptr
	PeakProcessMemoryUsed uintptr
	PeakJobMemoryUsed     uintptr
}

// ProcessTreeHandle owns a Windows Job Object assigned to a spawned subprocess
// so surviving descendants can still be terminated even if the direct parent
// exits before cancellation or timeout.
type ProcessTreeHandle struct {
	mu     sync.Mutex
	job    syscall.Handle
	closed bool
}

// AttachProcessTree creates a Windows Job Object with KILL_ON_JOB_CLOSE and
// assigns pid to it. Returns nil if the OS rejects assignment (for example if
// pid already exited or nested jobs are unsupported), allowing callers to fall
// back to TerminateProcessTree.
func AttachProcessTree(pid int) *ProcessTreeHandle {
	if pid <= 1 || pid > math.MaxInt32 {
		return nil
	}
	r1, _, _ := procCreateJobObjectW.Call(0, 0)
	if r1 == 0 {
		return nil
	}
	job := syscall.Handle(r1)

	var info winJobObjectExtendedLimitInfo
	info.BasicLimitInformation.LimitFlags = winJobObjectLimitKillOnJobClose
	okSet, _, _ := procSetInformationJobObject.Call(
		uintptr(job),
		uintptr(winJobObjectExtendedLimitInfoClass),
		uintptr(unsafe.Pointer(&info)),
		unsafe.Sizeof(info),
	)
	if okSet == 0 {
		_ = syscall.CloseHandle(job)
		return nil
	}

	procHandle, err := syscall.OpenProcess(winProcessSetQuota|winProcessTerminate, false, uint32(pid))
	if err != nil {
		_ = syscall.CloseHandle(job)
		return nil
	}
	okAssign, _, _ := procAssignProcessToJobObj.Call(uintptr(job), uintptr(procHandle))
	_ = syscall.CloseHandle(procHandle)
	if okAssign == 0 {
		_ = syscall.CloseHandle(job)
		return nil
	}
	return &ProcessTreeHandle{job: job}
}

// Terminate terminates all processes in the Windows Job Object and closes it.
func (h *ProcessTreeHandle) Terminate(_ context.Context) error {
	if h == nil {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed || h.job == 0 {
		return nil
	}
	r1, _, e1 := procTerminateJobObject.Call(uintptr(h.job), 1)
	closeErr := syscall.CloseHandle(h.job)
	h.job = 0
	h.closed = true
	if r1 == 0 {
		if e1 != nil && e1 != syscall.Errno(0) {
			return fmt.Errorf("TerminateJobObject failed: %w", e1)
		}
		return errors.New("TerminateJobObject failed")
	}
	return closeErr
}

// Close closes the underlying Windows Job Object handle.
func (h *ProcessTreeHandle) Close() error {
	if h == nil {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed || h.job == 0 {
		return nil
	}
	err := syscall.CloseHandle(h.job)
	h.job = 0
	h.closed = true
	return err
}

// IsDirectChildRunning reports whether pid is still actively running on Windows.
func IsDirectChildRunning(pid int) bool {
	if pid <= 1 || pid > math.MaxInt32 {
		return false
	}
	return isWindowsProcessAlive(pid)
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
