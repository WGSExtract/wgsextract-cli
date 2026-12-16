//go:build !linux && !darwin && !windows

package runner

import (
	"errors"
	"syscall"
	"time"
)

func waitDirectChildWithoutReap(pid int) error {
	for {
		err := SafeKillPID(pid, 0)
		if errors.Is(err, syscall.ESRCH) {
			return nil
		}
		time.Sleep(10 * time.Millisecond)
	}
}
