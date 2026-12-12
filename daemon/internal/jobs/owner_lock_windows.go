//go:build windows

package jobs

import (
	"errors"
	"syscall"
)

const (
	winQueryLimitedInfo = 0x1000
	winStillActive      = 259
)

func isPIDAlive(pid int) (alive bool, known bool) {
	if pid <= 0 {
		return false, true
	}
	h, err := syscall.OpenProcess(winQueryLimitedInfo, false, uint32(pid))
	if err != nil {
		if errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return true, true
		}
		return false, true
	}
	defer syscall.CloseHandle(h)
	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err != nil {
		return true, true
	}
	return code == winStillActive, true
}
