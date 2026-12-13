//go:build !windows

package jobs

import (
	"os"
	"syscall"
)

// dirEffectiveWritable checks whether the current process has effective write and search
// permission on existingDir without creating any files inside it.
func dirEffectiveWritable(existingDir string) bool {
	info, err := os.Stat(existingDir)
	if err != nil || !info.IsDir() {
		return false
	}
	if info.Mode().Perm()&0o222 == 0 {
		return false
	}
	const wOK, xOK = 0x2, 0x1
	return syscall.Access(existingDir, wOK|xOK) == nil
}
