//go:build !windows

package runner

import (
	"context"
	"errors"
	"os/exec"
	"syscall"
	"time"
)

const groupPollInterval = 50 * time.Millisecond

const canConfirmTreeByLivenessPlatform = true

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
	if pid <= 0 {
		return false
	}
	err := syscall.Kill(-pid, 0)
	if err == nil {
		return true
	}
	return errors.Is(err, syscall.EPERM)
}

func signalProcessGroup(pid int, sig syscall.Signal) {
	if pid <= 0 {
		return
	}
	err := syscall.Kill(-pid, sig)
	if err == nil || errors.Is(err, syscall.ESRCH) {
		return
	}
	// If part of the group cannot be signaled (for example a setuid helper), still signal the direct child.
	_ = syscall.Kill(pid, sig)
}

// TerminateProcessTree terminates the spawned process group with SIGTERM, waits up to grace
// for the entire process group to exit, and escalates to SIGKILL if any member remains alive.
func TerminateProcessTree(ctx context.Context, pid int, grace time.Duration) error {
	if pid <= 0 {
		return nil
	}
	if grace < 0 {
		grace = 0
	}
	signalProcessGroup(pid, syscall.SIGTERM)

	deadline := time.Now().Add(grace)
	for time.Now().Before(deadline) {
		if !IsProcessGroupAlive(pid) {
			return nil
		}
		if err := sleepContext(ctx, groupPollInterval); err != nil {
			return err
		}
	}

	signalProcessGroup(pid, syscall.SIGKILL)
	for IsProcessGroupAlive(pid) {
		if err := sleepContext(ctx, groupPollInterval); err != nil {
			return err
		}
	}
	return nil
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
