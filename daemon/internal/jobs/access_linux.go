//go:build linux

package jobs

import (
	"os"
	"syscall"
	"unsafe"
)

const (
	linuxATFDCWD    = -100
	linuxATEAccess  = 0x200
	linuxSysFaccat2 = 439 // faccessat2 on x86_64 and arm64
)

// dirEffectiveWritable checks via kernel faccessat2(AT_EACCESS) whether the current
// process's effective credentials have write+search permission on existingDir
// (respecting read-only mounts and ACLs, including for root) without creating any files.
func dirEffectiveWritable(existingDir string) bool {
	info, err := os.Stat(existingDir)
	if err != nil || !info.IsDir() {
		return false
	}
	if info.Mode().Perm()&0o222 == 0 {
		return false
	}
	p, err := syscall.BytePtrFromString(existingDir)
	if err != nil {
		return false
	}
	const wOK, xOK = 0x2, 0x1
	dirfd := int(linuxATFDCWD)
	_, _, errno := syscall.Syscall6(
		linuxSysFaccat2,
		uintptr(dirfd),
		uintptr(unsafe.Pointer(p)),
		uintptr(wOK|xOK),
		uintptr(linuxATEAccess),
		0,
		0,
	)
	if errno == 0 {
		return true
	}
	if errno == syscall.ENOSYS {
		return syscall.Access(existingDir, wOK|xOK) == nil
	}
	return false
}
