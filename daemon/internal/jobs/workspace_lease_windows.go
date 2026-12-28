//go:build windows

package jobs

import (
	"errors"
	"math"
	"syscall"
)

const (
	winProcessQueryLimitedInfo = 0x1000
	winStillActive             = 259
)

func pidExists(pid int) bool {
	if pid <= 0 || uint64(pid) > math.MaxUint32 {
		return false
	}
	h, err := syscall.OpenProcess(winProcessQueryLimitedInfo, false, uint32(pid))
	if err != nil {
		return errors.Is(err, syscall.ERROR_ACCESS_DENIED)
	}
	defer syscall.CloseHandle(h)
	var code uint32
	if err := syscall.GetExitCodeProcess(h, &code); err != nil {
		return true
	}
	return code == winStillActive
}
