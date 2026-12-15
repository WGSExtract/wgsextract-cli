//go:build !windows

package auth

import (
	"errors"
	"math"
	"syscall"
)

func isWindowsBusyErr(_ error) bool {
	return false
}

func lockProcessAlive(pid int) (alive bool, known bool) {
	if pid <= 1 || pid > math.MaxInt32 {
		// Never probe <= 1 or values outside 32-bit signed pid_t; treat as unknown
		// so callers preserve the lock instead of evicting it (#2711).
		return true, false
	}
	err := syscall.Kill(pid, 0)
	if err == nil || errors.Is(err, syscall.EPERM) {
		return true, true
	}
	if errors.Is(err, syscall.ESRCH) {
		return false, true
	}
	return true, false
}
