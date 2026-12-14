//go:build windows

package jobs

import (
	"os"
	"syscall"
)

// dirEffectiveWritable verifies via the Windows kernel ACL check that the current process
// token holds FILE_ADD_SUBDIRECTORY and FILE_LIST_DIRECTORY on existingDir without
// creating any probe files inside it.
func dirEffectiveWritable(existingDir string) bool {
	info, err := os.Stat(existingDir)
	if err != nil || !info.IsDir() {
		return false
	}
	p, err := syscall.UTF16PtrFromString(existingDir)
	if err != nil {
		return false
	}
	const (
		fileListDirectory       = 0x0001
		fileAddSubdirectory     = 0x0004
		fileFlagBackupSemantics = 0x02000000
	)
	h, err := syscall.CreateFile(
		p,
		fileListDirectory|fileAddSubdirectory,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE|syscall.FILE_SHARE_DELETE,
		nil,
		syscall.OPEN_EXISTING,
		fileFlagBackupSemantics,
		0,
	)
	if err != nil {
		return false
	}
	_ = syscall.CloseHandle(h)
	return true
}
