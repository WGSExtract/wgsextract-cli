//go:build darwin

package dataless

import (
	"runtime"
	"testing"

	"github.com/ebitengine/purego"
)

func TestThreadPolicyRunsOnDedicatedThread(t *testing.T) {
	if err := initLibSystem(); err != nil {
		t.Fatal(err)
	}
	handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
	if err != nil {
		t.Fatal(err)
	}
	defer purego.Dlclose(handle)
	var threadSelf func() uintptr
	purego.RegisterLibFunc(&threadSelf, handle, "pthread_self")
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	caller := threadSelf()
	var inside uintptr
	err = WithoutMaterialization(func() error { inside = threadSelf(); return nil })
	if err != nil {
		t.Fatal(err)
	}
	if inside == caller {
		t.Fatal("policy was changed on the caller's reusable thread")
	}
}
