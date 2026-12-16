//go:build !linux && !windows

package runner

import (
	"context"
	"errors"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func listProcesses() ([]procEntry, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "ps", "-axo", "pid=,ppid=,pgid=,stat=")
	raw, err := cmd.Output()
	if err != nil {
		return nil, false
	}
	lines := strings.Split(string(raw), "\n")
	out := make([]procEntry, 0, len(lines))
	for _, line := range lines {
		fields := strings.Fields(line)
		if len(fields) < 4 {
			continue
		}
		pid, err1 := strconv.Atoi(fields[0])
		ppid, err2 := strconv.Atoi(fields[1])
		pgid, err3 := strconv.Atoi(fields[2])
		if err1 != nil || err2 != nil || err3 != nil || pid <= 0 {
			continue
		}
		stat := fields[3]
		out = append(out, procEntry{
			pid:    pid,
			ppid:   ppid,
			pgid:   pgid,
			zombie: strings.HasPrefix(stat, "Z"),
		})
	}
	return out, true
}

func probeDirectChildLiveness(pid int) ChildLiveness {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "ps", "-o", "stat=", "-p", strconv.Itoa(pid))
	raw, err := cmd.Output()
	if err != nil {
		var exitErr *exec.ExitError
		if ctx.Err() == nil && errors.As(err, &exitErr) && exitErr.ExitCode() == 1 {
			if kerr := SafeKillPID(pid, 0); errors.Is(kerr, syscall.ESRCH) {
				return ChildLivenessExited
			}
		}
		return ChildLivenessUnknown
	}
	stat := strings.TrimSpace(string(raw))
	if stat == "" {
		if kerr := SafeKillPID(pid, 0); errors.Is(kerr, syscall.ESRCH) {
			return ChildLivenessExited
		}
		return ChildLivenessUnknown
	}
	if strings.HasPrefix(stat, "Z") {
		return ChildLivenessExited
	}
	return ChildLivenessRunning
}
