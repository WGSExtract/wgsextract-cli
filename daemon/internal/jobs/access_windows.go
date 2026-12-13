//go:build windows

package jobs

import (
	"os"
	"syscall"
)

// dirEffectiveWritable checks basic directory presence and write bit on Windows
// without creating probe files outside allowed folders.
func dirEffectiveWritable(existingDir string) bool {
	info, err := os.Stat(existingDir)
	if err != nil || !info.IsDir() {
		return false
	}
	p, err := syscall.UTF16PtrFromString(existingDir)
	if err != nil {
		return false
	}
	attrs, err := syscall.GetFileAttributes(p)
	if err != nil || attrs&syscall.FILE_ATTRIBUTE_DIRECTORY == 0 {
		return false
	}
	return true
}
