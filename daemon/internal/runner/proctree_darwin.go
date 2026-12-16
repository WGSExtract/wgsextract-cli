//go:build darwin

package runner

import (
	"sync"
	"syscall"
	"unsafe"

	"github.com/ebitengine/purego"
)

var (
	darwinWaitidOnce sync.Once
	darwinWaitidSym  uintptr
	darwinWaitidErr  error
)

func initDarwinWaitid() error {
	darwinWaitidOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinWaitidErr = err
			return
		}
		sym, serr := purego.Dlsym(handle, "waitid")
		if serr != nil {
			darwinWaitidErr = serr
			return
		}
		darwinWaitidSym = sym
	})
	return darwinWaitidErr
}

// darwinSyscallErrno decodes the 32-bit errno captured on the calling OS thread inside
// purego's syscallX assembly trampoline (which loads 64 bits from int *errno, so only
// the low 32 bits contain the errno value).
func darwinSyscallErrno(raw uintptr) syscall.Errno {
	e := int32(uint32(raw))
	if e <= 0 {
		return syscall.EIO
	}
	return syscall.Errno(e)
}

func waitDirectChildWithoutReap(pid int) error {
	if err := initDarwinWaitid(); err != nil {
		return err
	}
	const (
		pPID    = 1
		wExited = 0x00000004
		wNoWait = 0x00000020 // macOS <sys/wait.h> WNOWAIT
	)
	var siginfo [128]byte
	for {
		r1, _, rawErr := purego.SyscallN(
			darwinWaitidSym,
			pPID,
			uintptr(pid),
			uintptr(unsafe.Pointer(&siginfo[0])),
			wExited|wNoWait,
		)
		if int32(r1) == 0 {
			return nil
		}
		errno := darwinSyscallErrno(rawErr)
		if errno == syscall.EINTR {
			continue
		}
		if errno == syscall.ECHILD {
			return nil
		}
		return errno
	}
}
