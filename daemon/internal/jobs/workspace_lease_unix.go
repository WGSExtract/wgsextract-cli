//go:build !windows

package jobs

import (
	"errors"
	"math"
	"syscall"
)

func pidExists(pid int) bool {
	if pid <= 1 || pid > math.MaxInt32 {
		// Never probe <= 1 or values outside 32-bit signed pid_t; treat as not
		// proven dead so callers preserve the lease marker (#2711).
		return true
	}
	err := syscall.Kill(pid, 0)
	return err == nil || errors.Is(err, syscall.EPERM)
}
