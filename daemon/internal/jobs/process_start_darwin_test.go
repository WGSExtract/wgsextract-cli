//go:build darwin

package jobs

import (
	"os"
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
