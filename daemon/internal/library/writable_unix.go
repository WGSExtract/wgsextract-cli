//go:build !windows

package library

import (
	"os"
	"syscall"
)

const accessWriteOK = 0x2 // W_OK on POSIX (Linux, macOS, BSD)

// isDirWritable checks whether dir is writable without creating or modifying any files
// (equivalent to os.access(dir, os.W_OK) in src/wgsextract_cli/server/index_access.py).
func isDirWritable(dir string) bool {
	if os.Geteuid() == 0 {
		info, err := os.Stat(dir)
		if err != nil || !info.IsDir() {
			return false
		}
		if info.Mode().Perm()&0o222 == 0 {
			return false
		}
	}
	return syscall.Access(dir, accessWriteOK) == nil
}
