//go:build !windows

package runner

import (
	"context"
	"errors"
	"math"
	"strconv"
	"syscall"
	"testing"
	"time"
)

func TestSafeKillRejectsInvalidPIDsAndPGIDs(t *testing.T) {
	type killCall struct {
		pid int
		sig syscall.Signal
	}
	var calls []killCall
	origKill := unixKill
	unixKill = func(pid int, sig syscall.Signal) error {
		calls = append(calls, killCall{pid: pid, sig: sig})
		return nil
	}
	t.Cleanup(func() {
		unixKill = origKill
	})

	badPIDs := []int{-5, -1, 0, 1}
	if strconv.IntSize > 32 {
		for _, overflow := range []int64{math.MaxInt32 + 1, (1 << 32) - 1, (1 << 32) + 1} {
			badPIDs = append(badPIDs, int(overflow))
		}
	}

	for _, bad := range badPIDs {
		if err := SafeKillProcessGroup(bad, syscall.SIGTERM); !errors.Is(err, syscall.EINVAL) {
			t.Fatalf("SafeKillProcessGroup(%d, SIGTERM) = %v, want EINVAL", bad, err)
		}
		if err := SafeKillPID(bad, syscall.SIGTERM); !errors.Is(err, syscall.EINVAL) {
			t.Fatalf("SafeKillPID(%d, SIGTERM) = %v, want EINVAL", bad, err)
		}
		if alive := IsProcessGroupAlive(bad); alive {
			t.Fatalf("IsProcessGroupAlive(%d) = true, want false", bad)
		}
		if err := signalProcessGroup(bad, syscall.SIGTERM); !errors.Is(err, syscall.EINVAL) {
			t.Fatalf("signalProcessGroup(%d, SIGTERM) = %v, want EINVAL", bad, err)
		}
		if err := TerminateProcessTree(context.Background(), bad, 50*time.Millisecond); !errors.Is(err, syscall.EINVAL) {
			t.Fatalf("TerminateProcessTree(%d) = %v, want EINVAL", bad, err)
		}
	}
	if len(calls) != 0 {
		t.Fatalf("expected zero unixKill calls for invalid pids, got %+v", calls)
	}

	if err := SafeKillProcessGroup(424242, syscall.SIGTERM); err != nil {
		t.Fatalf("SafeKillProcessGroup(424242, SIGTERM) unexpected err: %v", err)
	}
	if err := SafeKillPID(math.MaxInt32, syscall.SIGKILL); err != nil {
		t.Fatalf("SafeKillPID(MaxInt32, SIGKILL) unexpected err: %v", err)
	}
	if len(calls) != 2 || calls[0] != (killCall{pid: -424242, sig: syscall.SIGTERM}) || calls[1] != (killCall{pid: math.MaxInt32, sig: syscall.SIGKILL}) {
		t.Fatalf("unexpected forwarded kill calls: %+v", calls)
	}
}
