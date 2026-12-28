//go:build darwin

package jobs

import (
	"github.com/ebitengine/purego"
	"os"
	"runtime"
	"testing"
	"unsafe"
)

func TestProcessStartUncertainSysctlFailureIsNotMissing(t *testing.T) {
	if err := initDarwinSysctl(); err != nil {
		t.Fatal(err)
	}
	original := darwinSysctlFn
	defer func() { darwinSysctlFn = original }()
	// A real invalid MIB produces a kernel error other than a missing PID.
	darwinSysctlFn = func(_ *int32, _ uint32, oldp unsafe.Pointer, oldlen *uintptr, newp unsafe.Pointer, newlen uintptr) int32 {
		mib := [2]int32{-1, -1}
		return original(&mib[0], 2, oldp, oldlen, newp, newlen)
	}
	_, status := processStartMicros(os.Getpid())
	if status != processStartAccessDenied {
		t.Fatalf("uncertain sysctl failure reported missing: %v", status)
	}
}

func TestProcessStartPinsSysctlErrnoThread(t *testing.T) {
	if err := initDarwinSysctl(); err != nil {
		t.Fatal(err)
	}
	handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
	if err != nil {
		t.Fatal(err)
	}
	defer purego.Dlclose(handle)
	var self func() uintptr
	purego.RegisterLibFunc(&self, handle, "pthread_self")
	syscallFn, errnoFn := darwinSysctlFn, darwinErrnoPtr
	defer func() { darwinSysctlFn = syscallFn; darwinErrnoPtr = errnoFn }()
	var thread uintptr
	darwinSysctlFn = func(_ *int32, _ uint32, oldp unsafe.Pointer, oldlen *uintptr, newp unsafe.Pointer, newlen uintptr) int32 {
		thread = self()
		mib := [2]int32{-1, -1}
		return syscallFn(&mib[0], 2, oldp, oldlen, newp, newlen)
	}
	darwinErrnoPtr = func() *int32 {
		for i := 0; i < 20; i++ {
			runtime.Gosched()
		}
		if got := self(); got != thread {
			t.Fatalf("errno migrated from OS thread %d to %d", thread, got)
		}
		return errnoFn()
	}
	for i := 0; i < 1000; i++ {
		processStartMicros(os.Getpid())
	}
}
