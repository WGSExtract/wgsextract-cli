//go:build windows

package library

import "os"

// isDirWritable checks whether dir is writable without creating or modifying any files,
// matching os.access(dir, os.W_OK) semantics on Windows.
func isDirWritable(dir string) bool {
	info, err := os.Stat(dir)
	if err != nil || !info.IsDir() {
		return false
	}
	return info.Mode().Perm()&0o200 != 0
}
