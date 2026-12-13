//go:build darwin

package jobs

import (
	"os"
	"sync"
	"syscall"
	"unsafe"

	"github.com/ebitengine/purego"
)

const (
	darwinATFDCWD   = -2
	darwinATEAccess = 0x10
)

var (
	darwinAccessOnce sync.Once
	darwinFaccessat  uintptr
	darwinAccessErr  error
)

func initDarwinFaccessat() error {
	darwinAccessOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinAccessErr = err
			return
		}
		sym, serr := purego.Dlsym(handle, "faccessat")
		if serr != nil {
			darwinAccessErr = serr
			return
		}
		darwinFaccessat = sym
	})
	return darwinAccessErr
}

// dirEffectiveWritable checks via Darwin faccessat(AT_EACCESS) whether the current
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
	const wOK, xOK = 0x2, 0x1
	if err := initDarwinFaccessat(); err != nil {
		return syscall.Access(existingDir, wOK|xOK) == nil
	}
	p, err := syscall.BytePtrFromString(existingDir)
	if err != nil {
		return false
	}
	dirfd := int(darwinATFDCWD)
	r1, _, _ := purego.SyscallN(
		darwinFaccessat,
		uintptr(dirfd),
		uintptr(unsafe.Pointer(p)),
		uintptr(wOK|xOK),
		uintptr(darwinATEAccess),
	)
	return int(int64(r1)) == 0
}
