package dataless

import (
	"context"
	"runtime"
	"sync"
)

// Darwin <sys/resource.h> and Windows cloud-offline attribute constants matching
// src/wgsextract_cli/core/dataless_io.py and gui/app/web/src/server/cloud-offline.ts.
const (
	IOPolTypeVFSMaterializeDatalessFiles int32 = 3
	IOPolScopeThread                     int32 = 1

	IOPolMaterializeDatalessFilesDefault int32 = 0
	IOPolMaterializeDatalessFilesOff     int32 = 1
	IOPolMaterializeDatalessFilesOn      int32 = 2

	// Darwin SF_DATALESS flag (<sys/stat.h>).
	DarwinSFDataless uint32 = 0x40000000

	// Windows cloud placeholder file attributes.
	WindowsFileAttributeDirectory          uint32 = 0x10
	WindowsFileAttributeOffline            uint32 = 0x1000
	WindowsFileAttributeRecallOnOpen       uint32 = 0x40000
	WindowsFileAttributeRecallOnDataAccess uint32 = 0x400000
	WindowsCloudOfflineMask                uint32 = WindowsFileAttributeOffline | WindowsFileAttributeRecallOnOpen | WindowsFileAttributeRecallOnDataAccess
)

var (
	policyHookMu sync.RWMutex
	policyHook   func(policy int32, fn func() error) error
)

// SetThreadPolicyHookForTest replaces the underlying thread-policy wrapper for tests
// and returns a restore function. Passing nil restores default platform behavior.
func SetThreadPolicyHookForTest(hook func(policy int32, fn func() error) error) func() {
	policyHookMu.Lock()
	prev := policyHook
	policyHook = hook
	policyHookMu.Unlock()
	return func() {
		policyHookMu.Lock()
		policyHook = prev
		policyHookMu.Unlock()
	}
}

func runThreadPolicy(policy int32, fn func() error) error {
	policyHookMu.RLock()
	hook := policyHook
	policyHookMu.RUnlock()
	if hook != nil {
		return hook(policy, fn)
	}
	return withThreadPolicy(policy, fn)
}

// IsWindowsCloudOfflineAttributes reports whether Win32 file attributes indicate
// a non-directory cloud placeholder that would recall on open/read.
func IsWindowsCloudOfflineAttributes(attrs uint32) bool {
	return (attrs&WindowsFileAttributeDirectory) == 0 && (attrs&WindowsCloudOfflineMask) != 0
}

// IsOnlineOnlyPath inspects platform metadata without opening or hydrating file data.
// On Darwin it checks SF_DATALESS; on Windows it checks GetFileAttributesEx cloud-offline flags.
// Fails closed (returns true) if metadata inspection fails unexpectedly.
func IsOnlineOnlyPath(ctx context.Context, filePath string) (bool, error) {
	if ctx != nil {
		if err := ctx.Err(); err != nil {
			return true, err
		}
	}
	if filePath == "" {
		return false, nil
	}
	return isOnlineOnlyPath(ctx, filePath)
}

// ProbeResult captures a live round-trip verification of macOS dataless IO policy control.
type ProbeResult struct {
	GOOS                    string `json:"goos"`
	GOARCH                  string `json:"goarch"`
	Supported               bool   `json:"supported"`
	InitialPolicy           int32  `json:"initialPolicy"`
	PolicyInsideScope       int32  `json:"policyInsideScope"`
	PolicyAfterRestore      int32  `json:"policyAfterRestore"`
	SetOffReturnCode        int32  `json:"setOffReturnCode"`
	RestoreReturnCode       int32  `json:"restoreReturnCode"`
	ConcurrentGoroutinesOK  int    `json:"concurrentGoroutinesOK"`
	ThreadIsolationVerified bool   `json:"threadIsolationVerified"`
}

// WithoutMaterialization prevents macOS from materializing cloud dataless files
// on the calling goroutine's pinned OS thread while fn executes, restoring the
// thread's prior policy before unlocking the thread. On non-Darwin OSes it calls fn directly.
func WithoutMaterialization(fn func() error) error {
	return runThreadPolicy(IOPolMaterializeDatalessFilesOff, fn)
}

// WithoutRecall prevents macOS from recalling/materializing cloud dataless files
// on the calling goroutine's pinned OS thread while fn executes.
func WithoutRecall(fn func() error) error {
	return WithoutMaterialization(fn)
}

// WithMaterialization explicitly allows dataless file materialization on the
// calling goroutine's pinned OS thread while fn executes.
func WithMaterialization(fn func() error) error {
	return runThreadPolicy(IOPolMaterializeDatalessFilesOn, fn)
}

// Probe exercises getiopolicy_np + setiopolicy_np(OFF) + restore + concurrent goroutine isolation.
func Probe() (ProbeResult, error) {
	return probePlatform(runtime.GOOS, runtime.GOARCH)
}
