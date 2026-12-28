//go:build darwin

package jobs

import (
	"encoding/binary"
	"runtime"
	"sync"
	"syscall"
	"unsafe"

	"github.com/ebitengine/purego"
)

const (
	darwinCtlKern     int32 = 1
	darwinKernProc    int32 = 14
	darwinKernProcPID int32 = 1
)

var (
	darwinSysOnce  sync.Once
	darwinSysErr   error
	darwinSysctlFn func(name *int32, namelen uint32, oldp unsafe.Pointer, oldlenp *uintptr, newp unsafe.Pointer, newlen uintptr) int32
	darwinErrnoPtr func() *int32
)

func initDarwinSysctl() error {
	darwinSysOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinSysErr = err
			return
		}
		purego.RegisterLibFunc(&darwinSysctlFn, handle, "sysctl")
		purego.RegisterLibFunc(&darwinErrnoPtr, handle, "__error")
	})
	return darwinSysErr
}

func processStartMicros(pid int) (int64, processStartStatus) {
	if pid <= 0 {
		return 0, processStartMissing
	}
	if err := initDarwinSysctl(); err != nil {
		return 0, processStartAccessDenied
	}
	mib := [4]int32{darwinCtlKern, darwinKernProc, darwinKernProcPID, int32(pid)}
	var buf [1024]byte
	oldlen := uintptr(len(buf))
	// errno belongs to the OS thread that performed sysctl.
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	rc := darwinSysctlFn(&mib[0], 4, unsafe.Pointer(&buf[0]), &oldlen, nil, 0)
	if rc != 0 {
		if darwinErrnoPtr != nil {
			if p := darwinErrnoPtr(); p != nil {
				eno := syscall.Errno(*p)
				if eno == syscall.ESRCH {
					return 0, processStartMissing
				}
			}
		}
		return 0, processStartAccessDenied
	}
	// macOS returns oldlen == 0 when the PID does not exist.
	// struct kinfo_proc begins with struct extern_proc whose first field is struct timeval __p_starttime
	// ({ int64 tv_sec; int32 tv_usec; int32 _pad; } on 64-bit darwin).
	if oldlen < 16 {
		return 0, processStartMissing
	}
	tvSec := int64(binary.LittleEndian.Uint64(buf[0:8]))
	tvUsec := int64(int32(binary.LittleEndian.Uint32(buf[8:12])))
	return tvSec*1_000_000 + tvUsec, processStartOK
}
