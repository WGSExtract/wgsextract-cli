//go:build darwin

package library

import (
	"context"
	"runtime"
	"syscall"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"github.com/ebitengine/purego"
)

func TestSuggestPreviewReturnsKernelPolicyFailure(t *testing.T) {
	handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
	if err != nil {
		t.Fatal(err)
	}
	defer purego.Dlclose(handle)
	var setPolicy func(int32, int32, int32) int32
	var errnoPtr func() *int32
	purego.RegisterLibFunc(&setPolicy, handle, "setiopolicy_np")
	purego.RegisterLibFunc(&errnoPtr, handle, "__error")
	// Exercise a real kernel rejection, not a fabricated wrapper error.
	restore := dataless.SetThreadPolicyHookForTest(func(_ int32, _ func() error) error {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		if rc := setPolicy(dataless.IOPolTypeVFSMaterializeDatalessFiles, dataless.IOPolScopeThread, -1); rc != -1 {
			t.Fatalf("invalid policy unexpectedly accepted: %d", rc)
		}
		return syscall.Errno(*errnoPtr())
	})
	defer restore()
	svc := NewService(Options{AllowedRoots: []string{realTempDir(t)}})
	preview, err := svc.SuggestPreviewSnapshot(context.Background())
	if err == nil || preview != nil {
		t.Fatalf("kernel policy failure became successful preview: %+v, %v", preview, err)
	}
}
