//go:build windows

package jobs

import (
	"errors"
	"os"
	"syscall"
	"unsafe"
)

const (
	winLockfileFailImmediately = 0x00000001
	winLockfileExclusiveLock   = 0x00000002
	winErrSharingViolation     = syscall.Errno(32)
	winErrLockViolation        = syscall.Errno(33)
)

var (
	modKernel32      = syscall.NewLazyDLL("kernel32.dll")
	procLockFileEx   = modKernel32.NewProc("LockFileEx")
	procUnlockFileEx = modKernel32.NewProc("UnlockFileEx")
)

func tryKernelLock(f *os.File) (bool, error) {
	var ov syscall.Overlapped
	// Lock byte 0 (length 1) exclusively and non-blockingly, matching msvcrt.locking(fd, LK_NBLCK, 1)
	// in src/wgsextract_cli/core/file_lock.py.
	r1, _, err := procLockFileEx.Call(
		uintptr(f.Fd()),
		uintptr(winLockfileExclusiveLock|winLockfileFailImmediately),
		0,
		1,
		0,
		uintptr(unsafe.Pointer(&ov)),
	)
	if r1 != 0 {
		return true, nil
	}
	if errors.Is(err, winErrLockViolation) || errors.Is(err, winErrSharingViolation) || errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
		return false, nil
	}
	return false, err
}

func unlockKernelLock(f *os.File) error {
	var ov syscall.Overlapped
	r1, _, err := procUnlockFileEx.Call(
		uintptr(f.Fd()),
		0,
		1,
		0,
		uintptr(unsafe.Pointer(&ov)),
	)
	if r1 != 0 {
		return nil
	}
	return err
}
