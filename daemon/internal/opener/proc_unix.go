//go:build !windows

package opener

import (
	"os/exec"
	"syscall"
)

func configureDetached(proc *exec.Cmd, _ Command) {
	// Start the external browser/file-manager in its own session so daemon teardown
	// or process-group signals never terminate the user's opened window (#2647).
	proc.SysProcAttr = &syscall.SysProcAttr{
		Setsid: true,
	}
}
