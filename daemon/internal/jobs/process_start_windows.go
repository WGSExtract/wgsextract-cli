//go:build windows

package jobs

import (
	"errors"
	"syscall"
)

func processStartMicros(pid int) (int64, processStartStatus) {
	if pid <= 0 {
		return 0, processStartMissing
	}
	h, err := syscall.OpenProcess(winProcessQueryLimitedInfo, false, uint32(pid))
	if err != nil {
		if errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return 0, processStartAccessDenied
		}
		return 0, processStartMissing
	}
	defer syscall.CloseHandle(h)

	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err == nil && code != winStillActive {
		return 0, processStartMissing
	}

	var creation, exit, kernel, user syscall.Filetime
	if err := syscall.GetProcessTimes(h, &creation, &exit, &kernel, &user); err != nil {
		if errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return 0, processStartAccessDenied
		}
		return 0, processStartMissing
	}
	return creation.Nanoseconds() / 1000, processStartOK
}
