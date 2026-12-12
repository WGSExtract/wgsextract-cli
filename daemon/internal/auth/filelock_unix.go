//go:build !windows

package auth

import (
	"errors"
	"syscall"
)

func isWindowsBusyErr(_ error) bool {
	return false
}

func lockProcessAlive(pid int) (alive bool, known bool) {
	if pid <= 0 {
		return false, true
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
