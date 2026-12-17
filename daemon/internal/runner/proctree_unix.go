//go:build !windows

package runner

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os"
	"os/exec"
	"syscall"
	"time"
)

var unixKill = syscall.Kill

// SafeKillProcessGroup sends sig to the POSIX process group headed by pgid
// if and only if 2 <= pgid <= math.MaxInt32. Rejecting pgid <= 1 prevents
// kill(0, sig) (our own process group) and kill(-1, sig) (every process owned
// by the user); rejecting pgid > math.MaxInt32 prevents 64-bit -> pid_t (int32)
// narrowing to -1 or 0 (#2711).
func SafeKillProcessGroup(pgid int, sig syscall.Signal) error {
	if pgid <= 1 || pgid > math.MaxInt32 {
		return fmt.Errorf("refusing to signal invalid process group id %d: %w", pgid, syscall.EINVAL)
	}
	return unixKill(-pgid, sig)
}

// SafeKillPID sends sig to pid if and only if 2 <= pid <= math.MaxInt32.
// Rejecting <= 1 or > math.MaxInt32 prevents kill(0, sig), kill(-1, sig),
// signalling PID 1, or int32 narrowing wraparound (#2711).
func SafeKillPID(pid int, sig syscall.Signal) error {
	if pid <= 1 || pid > math.MaxInt32 {
		return fmt.Errorf("refusing to signal invalid pid %d: %w", pid, syscall.EINVAL)
	}
	return unixKill(pid, sig)
}

type procEntry struct {
	pid    int
	ppid   int
	pgid   int
	zombie bool
}

const groupPollInterval = 50 * time.Millisecond

const canConfirmTreeByLivenessPlatform = true

// ChildLiveness reports whether a direct child process is running, exited (zombie/gone),
// or indeterminate (for example when /proc or ps is unavailable).
type ChildLiveness int

const (
	ChildLivenessUnknown ChildLiveness = iota
	ChildLivenessRunning
	ChildLivenessExited
)

// ProcessTreeHandle is a no-op handle on Unix where POSIX process groups
// (Setpgid: true) and /proc/ps traversal provide tree ownership.
type ProcessTreeHandle struct{}

// StartProcessInTree configures cmd in its own POSIX process group and starts it.
func StartProcessInTree(cmd *exec.Cmd, showWindow bool) (*ProcessTreeHandle, error) {
	ConfigureProcessGroup(cmd, showWindow)
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return nil, nil
}

// Terminate is a no-op on Unix.
func (h *ProcessTreeHandle) Terminate(_ context.Context) error { return nil }

// Close is a no-op on Unix.
func (h *ProcessTreeHandle) Close() error { return nil }

// ProbeDirectChildLiveness reports whether pid is running, exited (zombie/gone),
// or indeterminate without reaping it.
func ProbeDirectChildLiveness(pid int) ChildLiveness {
	if pid <= 1 || pid > math.MaxInt32 {
		return ChildLivenessExited
	}
	return probeDirectChildLiveness(pid)
}

// WaitDirectChildWithoutReap blocks until direct child pid exits WITHOUT reaping
// it (using waitid(P_PID, pid, WEXITED|WNOWAIT) on Linux/Darwin), keeping pid
// pinned as a zombie against OS PID recycling until cmd.Wait() reaps it.
func WaitDirectChildWithoutReap(pid int) error {
	if pid <= 1 || pid > math.MaxInt32 {
		return nil
	}
	return waitDirectChildWithoutReap(pid)
}

// IsDirectChildRunning reports whether pid is confirmed running (neither exited
// nor zombie) without reaping it.
func IsDirectChildRunning(pid int) bool {
	return ProbeDirectChildLiveness(pid) == ChildLivenessRunning
}

// ConfigureProcessGroup puts cmd in its own OS process group so TerminateProcessTree
// can cleanly signal and kill the worker and every descendant it spawns.
func ConfigureProcessGroup(cmd *exec.Cmd, showWindow bool) {
	configureProcessGroup(cmd, showWindow)
}

// ExitSignalName returns the terminating signal name for an ExitError, if signaled.
func ExitSignalName(ps *exec.ExitError) string {
	return exitSignalName(ps)
}

func configureProcessGroup(cmd *exec.Cmd, _ bool) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Setpgid: true,
	}
}

// IsProcessGroupAlive reports whether the POSIX process group headed by pid still has
// at least one live member. Spawned children are process-group leaders (Setpgid: true),
// so the kernel keeps PGID == pid allocated until every member in the group exits.
func IsProcessGroupAlive(pid int) bool {
	err := SafeKillProcessGroup(pid, 0)
	if err == nil {
		return true
	}
	return errors.Is(err, syscall.EPERM)
}

func signalProcessGroup(pid int, sig syscall.Signal) error {
	err := SafeKillProcessGroup(pid, sig)
	if err == nil || errors.Is(err, syscall.ESRCH) {
		return nil
	}
	if errors.Is(err, syscall.EINVAL) {
		return err
	}
	// If part of the group cannot be signaled (for example a setuid helper), still signal the direct child.
	if kerr := SafeKillPID(pid, sig); kerr != nil && !errors.Is(kerr, syscall.ESRCH) {
		return kerr
	}
	return nil
}

// TerminateProcessTree terminates the spawned process, all of its recursive descendants
// (including tools started in separate sessions/process groups), and its process group with
// SIGTERM, waits up to grace for all non-zombie members to exit, and escalates to SIGKILL.
func TerminateProcessTree(ctx context.Context, pid int, grace time.Duration) error {
	if pid <= 1 || pid > math.MaxInt32 {
		return fmt.Errorf("refusing to terminate invalid pid %d: %w", pid, syscall.EINVAL)
	}
	if grace < 0 {
		grace = 0
	}
	ownPID := os.Getpid()
	ownPGID, _ := syscall.Getpgid(ownPID)

	trackedPIDs := map[int]struct{}{}
	trackedPGIDs := map[int]struct{}{}
	if pid != ownPID {
		trackedPIDs[pid] = struct{}{}
	}
	if pid > 1 && pid != ownPGID {
		trackedPGIDs[pid] = struct{}{}
	}

	collectAndCheckAlive := func() bool {
		procs, ok := listProcesses()
		if !ok {
			return IsProcessGroupAlive(pid)
		}
		byPID := make(map[int]procEntry, len(procs))
		children := make(map[int][]int, len(procs))
		byPGID := make(map[int][]int, len(procs))
		for _, p := range procs {
			byPID[p.pid] = p
			if p.ppid > 0 {
				children[p.ppid] = append(children[p.ppid], p.pid)
			}
			if p.pgid > 0 {
				byPGID[p.pgid] = append(byPGID[p.pgid], p.pid)
			}
		}

		// Expand tracked set recursively across PPID links and tracked PGIDs so
		// descendants spawned in separate sessions (e.g. setsid / start_new_session)
		// are captured before the parent exits and reparents them.
		queue := make([]int, 0, len(trackedPIDs))
		for p := range trackedPIDs {
			queue = append(queue, p)
		}
		for pg := range trackedPGIDs {
			for _, member := range byPGID[pg] {
				if member == ownPID {
					continue
				}
				if _, seen := trackedPIDs[member]; !seen {
					trackedPIDs[member] = struct{}{}
					queue = append(queue, member)
				}
			}
		}
		for len(queue) > 0 {
			cur := queue[0]
			queue = queue[1:]
			if pe, exists := byPID[cur]; exists {
				if pe.pgid > 1 && pe.pgid == pe.pid && pe.pgid != ownPGID {
					if _, seen := trackedPGIDs[pe.pgid]; !seen {
						trackedPGIDs[pe.pgid] = struct{}{}
						for _, member := range byPGID[pe.pgid] {
							if member == ownPID {
								continue
							}
							if _, mseen := trackedPIDs[member]; !mseen {
								trackedPIDs[member] = struct{}{}
								queue = append(queue, member)
							}
						}
					}
				}
			}
			for _, child := range children[cur] {
				if child == ownPID {
					continue
				}
				if _, seen := trackedPIDs[child]; !seen {
					trackedPIDs[child] = struct{}{}
					queue = append(queue, child)
				}
			}
		}

		for p := range trackedPIDs {
			if pe, exists := byPID[p]; exists && !pe.zombie {
				return true
			}
		}
		for pg := range trackedPGIDs {
			for _, member := range byPGID[pg] {
				if member == ownPID {
					continue
				}
				if pe, exists := byPID[member]; exists && !pe.zombie {
					return true
				}
			}
		}
		return false
	}

	signalTracked := func(sig syscall.Signal) {
		for pg := range trackedPGIDs {
			if pg > 1 && pg <= math.MaxInt32 && pg != ownPGID {
				_ = signalProcessGroup(pg, sig)
			}
		}
		for p := range trackedPIDs {
			if p > 1 && p <= math.MaxInt32 && p != ownPID {
				_ = SafeKillPID(p, sig)
			}
		}
	}

	if !collectAndCheckAlive() {
		return nil
	}
	signalTracked(syscall.SIGTERM)

	deadline := time.Now().Add(grace)
	for time.Now().Before(deadline) {
		if !collectAndCheckAlive() {
			return nil
		}
		if err := sleepContext(ctx, groupPollInterval); err != nil {
			return err
		}
	}

	for {
		alive := collectAndCheckAlive()
		if !alive {
			return nil
		}
		signalTracked(syscall.SIGKILL)
		if !collectAndCheckAlive() {
			return nil
		}
		if err := sleepContext(ctx, groupPollInterval); err != nil {
			return err
		}
	}
}

func exitSignalName(ps *exec.ExitError) string {
	if ps == nil || ps.ProcessState == nil {
		return ""
	}
	if ws, ok := ps.ProcessState.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
		return ws.Signal().String()
	}
	return ""
}

func sleepContext(ctx context.Context, d time.Duration) error {
	timer := time.NewTimer(d)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}
