//go:build windows

package auth

import (
	"errors"
	"os"
	"syscall"
)

const (
	processQueryLimitedInformation = 0x1000
	statusStillActive              = 259
	winErrSharingViolation         = syscall.Errno(32)
	winErrLockViolation            = syscall.Errno(33)
)

func isWindowsBusyErr(err error) bool {
	return os.IsPermission(err) ||
		errors.Is(err, syscall.ERROR_ACCESS_DENIED) ||
		errors.Is(err, winErrSharingViolation) ||
		errors.Is(err, winErrLockViolation)
}

func lockProcessAlive(pid int) (alive bool, known bool) {
	if pid <= 0 {
		return false, true
	}
	h, err := syscall.OpenProcess(processQueryLimitedInformation, false, uint32(pid))
	if err != nil {
		if errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return true, true
		}
		return false, true
	}
	defer syscall.CloseHandle(h)
	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err != nil {
		return true, false
	}
	return code == statusStillActive, true
}
