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
	mode := info.Mode().Perm()
	if mode&0o222 == 0 {
		return false
	}
	euid := os.Geteuid()
	if euid == 0 {
		return true
	}
	if os.Getuid() == euid && os.Getgid() == os.Getegid() {
		const wOK, xOK = 0x2, 0x1
		return syscall.Access(existingDir, wOK|xOK) == nil
	}
	st, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return false
	}
	if int(st.Uid) == euid {
		return mode&0o300 == 0o300
	}
	if int(st.Gid) == os.Getegid() {
		return mode&0o030 == 0o030
	}
	if groups, gerr := os.Getgroups(); gerr == nil {
		for _, g := range groups {
			if g == int(st.Gid) {
				return mode&0o030 == 0o030
			}
		}
	}
	return mode&0o003 == 0o003
}
