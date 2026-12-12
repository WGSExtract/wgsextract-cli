//go:build windows

package opener

import (
	"os/exec"
	"syscall"
)

const createNewProcessGroup = 0x00000200

func configureDetached(proc *exec.Cmd, c Command) {
	attr := &syscall.SysProcAttr{
		CreationFlags: createNewProcessGroup,
		HideWindow:    !c.Explorer,
	}
	if c.WindowsVerbatim && len(c.Args) == 1 {
		// Pass /select,"C:\path with spaces" verbatim to CreateProcessW so Go's
		// default argument escaping does not break Explorer's /select parser.
		attr.CmdLine = c.Executable + " " + c.Args[0]
	}
	proc.SysProcAttr = attr
}
