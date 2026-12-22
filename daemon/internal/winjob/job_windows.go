//go:build windows

package winjob

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os/exec"
	"sync"
	"syscall"
	"unsafe"
)

const (
	winProcessSetQuota                 = 0x0100
	winProcessTerminate                = 0x0001
	winCreateSuspended                 = 0x00000004
	winJobObjectExtendedLimitInfoClass = 9
	winJobObjectLimitKillOnJobClose    = 0x00002000
	winTH32CSSnapThread                = 0x00000004
	winThreadSuspendResume             = 0x0002
)

var (
	modKernel32ProcTree          = syscall.NewLazyDLL("kernel32.dll")
	procCreateJobObjectW         = modKernel32ProcTree.NewProc("CreateJobObjectW")
	procSetInformationJobObject  = modKernel32ProcTree.NewProc("SetInformationJobObject")
	procAssignProcessToJobObj    = modKernel32ProcTree.NewProc("AssignProcessToJobObject")
	procTerminateJobObject       = modKernel32ProcTree.NewProc("TerminateJobObject")
	procCreateToolhelp32Snapshot = modKernel32ProcTree.NewProc("CreateToolhelp32Snapshot")
	procThread32First            = modKernel32ProcTree.NewProc("Thread32First")
	procThread32Next             = modKernel32ProcTree.NewProc("Thread32Next")
	procOpenThread               = modKernel32ProcTree.NewProc("OpenThread")
	procResumeThread             = modKernel32ProcTree.NewProc("ResumeThread")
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
	_                     winJobObjectBasicLimitPad
	IoInfo                winIOCounters
	ProcessMemoryLimit    uintptr
	JobMemoryLimit        uintptr
	PeakProcessMemoryUsed uintptr
	PeakJobMemoryUsed     uintptr
}

type winThreadEntry32 struct {
	Size           uint32
	Usage          uint32
	ThreadID       uint32
	OwnerProcessID uint32
	BasePri        int32
	DeltaPri       int32
	Flags          uint32
}

// ProcessTreeHandle owns a Windows Job Object assigned to a spawned subprocess
// so surviving descendants can still be terminated even if the direct parent
// exits before cancellation or timeout.
type ProcessTreeHandle struct {
	mu     sync.Mutex
	job    syscall.Handle
	closed bool
}

func createKillOnCloseJobObject() (syscall.Handle, error) {
	r1, _, e1 := procCreateJobObjectW.Call(0, 0)
	if r1 == 0 {
		if e1 != nil && e1 != syscall.Errno(0) {
			return 0, fmt.Errorf("CreateJobObjectW failed: %w", e1)
		}
		return 0, errors.New("CreateJobObjectW failed")
	}
	job := syscall.Handle(r1)
	var info winJobObjectExtendedLimitInfo
	info.BasicLimitInformation.LimitFlags = winJobObjectLimitKillOnJobClose
	okSet, _, e2 := procSetInformationJobObject.Call(
		uintptr(job),
		uintptr(winJobObjectExtendedLimitInfoClass),
		uintptr(unsafe.Pointer(&info)),
		unsafe.Sizeof(info),
	)
	if okSet == 0 {
		_ = syscall.CloseHandle(job)
		if e2 != nil && e2 != syscall.Errno(0) {
			return 0, fmt.Errorf("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: %w", e2)
		}
		return 0, errors.New("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed")
	}
	return job, nil
}

func assignPIDToJobObject(job syscall.Handle, pid int) error {
	if job == 0 {
		return errors.New("cannot assign process to nil Job Object")
	}
	if pid <= 1 || pid > math.MaxInt32 {
		return fmt.Errorf("refusing to assign invalid pid %d to Job Object: %w", pid, syscall.EINVAL)
	}
	procHandle, err := syscall.OpenProcess(winProcessSetQuota|winProcessTerminate, false, uint32(pid))
	if err != nil {
		return fmt.Errorf("OpenProcess(%d) for Job Object assignment failed: %w", pid, err)
	}
	okAssign, _, e1 := procAssignProcessToJobObj.Call(uintptr(job), uintptr(procHandle))
	_ = syscall.CloseHandle(procHandle)
	if okAssign == 0 {
		if e1 != nil && e1 != syscall.Errno(0) {
			return fmt.Errorf("AssignProcessToJobObject(%d) failed: %w", pid, e1)
		}
		return fmt.Errorf("AssignProcessToJobObject(%d) failed", pid)
	}
	return nil
}

func resumeProcessPrimaryThreads(pid uint32) error {
	snapRaw, _, e1 := procCreateToolhelp32Snapshot.Call(winTH32CSSnapThread, 0)
	snap := syscall.Handle(snapRaw)
	if snap == syscall.InvalidHandle || snap == 0 {
		if e1 != nil && e1 != syscall.Errno(0) {
			return fmt.Errorf("CreateToolhelp32Snapshot failed: %w", e1)
		}
		return errors.New("CreateToolhelp32Snapshot failed")
	}
	defer syscall.CloseHandle(snap)

	var te winThreadEntry32
	te.Size = uint32(unsafe.Sizeof(te))
	ok, _, e2 := procThread32First.Call(uintptr(snap), uintptr(unsafe.Pointer(&te)))
	if ok == 0 {
		if e2 != nil && e2 != syscall.Errno(0) {
			return fmt.Errorf("Thread32First failed: %w", e2)
		}
		return errors.New("Thread32First failed")
	}

	resumed := 0
	var lastErr error
	for {
		if te.OwnerProcessID == pid {
			thRaw, _, oe := procOpenThread.Call(winThreadSuspendResume, 0, uintptr(te.ThreadID))
			if thRaw != 0 {
				th := syscall.Handle(thRaw)
				prev, _, re := procResumeThread.Call(uintptr(th))
				_ = syscall.CloseHandle(th)
				// ResumeThread returns DWORD ((DWORD)-1 == 0xFFFFFFFF on failure).
				// Compare as uint32 so 64-bit Windows never misses 0x00000000FFFFFFFF.
				if uint32(prev) == ^uint32(0) {
					if re != nil && re != syscall.Errno(0) {
						lastErr = fmt.Errorf("ResumeThread(%d) failed: %w", te.ThreadID, re)
					} else {
						lastErr = fmt.Errorf("ResumeThread(%d) failed", te.ThreadID)
					}
				} else {
					resumed++
				}
			} else if oe != nil && oe != syscall.Errno(0) {
				lastErr = fmt.Errorf("OpenThread(%d) failed: %w", te.ThreadID, oe)
			}
		}
		te.Size = uint32(unsafe.Sizeof(te))
		nextOK, _, _ := procThread32Next.Call(uintptr(snap), uintptr(unsafe.Pointer(&te)))
		if nextOK == 0 {
			break
		}
	}
	if resumed > 0 {
		return nil
	}
	if lastErr != nil {
		return lastErr
	}
	return fmt.Errorf("no suspended thread found for pid %d", pid)
}

// StartProcessInTree fails closed if Windows Job Object ownership cannot be
// established: it creates a KILL_ON_JOB_CLOSE Job Object before cmd.Start(),
// starts cmd suspended (CREATE_SUSPENDED), assigns it to the Job Object before
// any instruction runs, and only then resumes the primary thread. On any failure
// after cmd.Start(), the still-suspended child is killed and reaped without
// calling ResumeThread.
func StartProcessInTree(cmd *exec.Cmd, showWindow bool) (*ProcessTreeHandle, error) {
	job, err := createKillOnCloseJobObject()
	if err != nil {
		return nil, err
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: !showWindow}
	cmd.SysProcAttr.CreationFlags |= winCreateSuspended
	if err := cmd.Start(); err != nil {
		_ = syscall.CloseHandle(job)
		return nil, err
	}

	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}
	if err := assignPIDToJobObject(job, pid); err != nil {
		_ = syscall.CloseHandle(job)
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		_ = cmd.Wait()
		return nil, err
	}

	if err := resumeProcessPrimaryThreads(uint32(pid)); err != nil {
		_, _, _ = procTerminateJobObject.Call(uintptr(job), 1)
		_ = syscall.CloseHandle(job)
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		_ = cmd.Wait()
		return nil, err
	}

	return &ProcessTreeHandle{job: job}, nil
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
