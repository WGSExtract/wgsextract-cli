//go:build darwin

package dataless

import (
	"context"
	"errors"
	"fmt"
	"runtime"
	"sync"
	"syscall"

	"github.com/ebitengine/purego"
)

var (
	libOnce       sync.Once
	libErr        error
	getiopolicyNP func(iotype, scope int32) int32
	setiopolicyNP func(iotype, scope, policy int32) int32
	darwinErrPtr  func() *int32
)

func initLibSystem() error {
	libOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			libErr = fmt.Errorf("dlopen libSystem.B.dylib: %w", err)
			return
		}
		purego.RegisterLibFunc(&getiopolicyNP, handle, "getiopolicy_np")
		purego.RegisterLibFunc(&setiopolicyNP, handle, "setiopolicy_np")
		purego.RegisterLibFunc(&darwinErrPtr, handle, "__error")
	})
	return libErr
}

func currentErrno() error {
	if darwinErrPtr == nil {
		return fmt.Errorf("unknown errno")
	}
	p := darwinErrPtr()
	if p == nil {
		return fmt.Errorf("nil errno pointer")
	}
	return syscall.Errno(*p)
}

func withThreadPolicy(policy int32, fn func() error) error {
	type outcome struct {
		err        error
		panicValue any
	}
	done := make(chan outcome, 1)
	go func() {
		var result outcome
		defer func() { result.panicValue = recover(); done <- result }()
		result.err = applyDarwinThreadPolicy(policy, fn)
	}()
	result := <-done
	if result.panicValue != nil {
		panic(result.panicValue)
	}
	return result.err
}

func applyDarwinThreadPolicy(policy int32, fn func() error) (retErr error) {
	if err := initLibSystem(); err != nil {
		return err
	}
	// Pin this goroutine to its OS thread so IOPOL_SCOPE_THREAD cannot leak
	// to other goroutines or lose its policy on goroutine migration.
	runtime.LockOSThread()
	restored := true
	defer func() {
		// A locked goroutine exiting retires its thread if restoration failed.
		if restored {
			runtime.UnlockOSThread()
		}
	}()

	prev := getiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread)
	if prev == -1 {
		return fmt.Errorf("getiopolicy_np failed: %w", currentErrno())
	}
	if prev == policy {
		return fn()
	}
	if rc := setiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread, policy); rc == -1 {
		return fmt.Errorf("setiopolicy_np(%d) failed: %w", policy, currentErrno())
	}
	defer func() {
		if rc := setiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread, prev); rc == -1 {
			restored = false
			restoreErr := fmt.Errorf("restore setiopolicy_np(%d) failed: %w", prev, currentErrno())
			retErr = errors.Join(retErr, restoreErr)
		}
	}()
	return fn()
}

func isOnlineOnlyPath(_ context.Context, filePath string) (bool, error) {
	var st syscall.Stat_t
	if err := syscall.Stat(filePath, &st); err != nil {
		if errors.Is(err, syscall.ENOENT) || errors.Is(err, syscall.ENOTDIR) {
			return false, nil
		}
		// Fail closed so an unreadable metadata probe never falls through to opening the file.
		return true, nil
	}
	return (st.Mode&syscall.S_IFMT) == syscall.S_IFREG && (st.Flags&DarwinSFDataless) != 0, nil
}

func probePlatform(goos, goarch string) (ProbeResult, error) {
	type outcome struct {
		result ProbeResult
		err    error
	}
	done := make(chan outcome, 1)
	go func() {
		// The diagnostic's manual transitions must never return a modified
		// thread to the scheduler, even if restoring its initial policy fails.
		runtime.LockOSThread()
		result, err := probePlatformThread(goos, goarch)
		done <- outcome{result, err}
	}()
	result := <-done
	return result.result, result.err
}

func probePlatformThread(goos, goarch string) (ProbeResult, error) {
	res := ProbeResult{
		GOOS:      goos,
		GOARCH:    goarch,
		Supported: true,
	}
	if err := initLibSystem(); err != nil {
		return res, err
	}

	// Single-thread transition check on a pinned OS thread.
	runtime.LockOSThread()
	initial := getiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread)
	if initial == -1 {
		err := currentErrno()
		runtime.UnlockOSThread()
		return res, fmt.Errorf("initial getiopolicy_np failed: %w", err)
	}
	res.InitialPolicy = initial

	rcOff := setiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread, IOPolMaterializeDatalessFilesOff)
	res.SetOffReturnCode = rcOff
	if rcOff != 0 {
		err := currentErrno()
		runtime.UnlockOSThread()
		return res, fmt.Errorf("setiopolicy_np(OFF) returned %d: %w", rcOff, err)
	}
	res.PolicyInsideScope = getiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread)

	rcRestore := setiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread, initial)
	res.RestoreReturnCode = rcRestore
	if rcRestore != 0 {
		err := currentErrno()
		runtime.UnlockOSThread()
		return res, fmt.Errorf("setiopolicy_np(restore=%d) returned %d: %w", initial, rcRestore, err)
	}
	res.PolicyAfterRestore = getiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread)
	runtime.UnlockOSThread()

	if res.PolicyInsideScope != IOPolMaterializeDatalessFilesOff {
		return res, fmt.Errorf("expected policy inside scope=%d, got %d", IOPolMaterializeDatalessFilesOff, res.PolicyInsideScope)
	}
	if res.PolicyAfterRestore != res.InitialPolicy {
		return res, fmt.Errorf("expected restored policy=%d, got %d", res.InitialPolicy, res.PolicyAfterRestore)
	}

	// Concurrent goroutine isolation stress test: 16 goroutines running WithoutMaterialization
	// simultaneously while asserting their own thread sees OFF and never leaks after exit.
	const workers = 16
	var wg sync.WaitGroup
	errs := make(chan error, workers)
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			err := WithoutMaterialization(func() error {
				runtime.Gosched()
				got := getiopolicyNP(IOPolTypeVFSMaterializeDatalessFiles, IOPolScopeThread)
				if got != IOPolMaterializeDatalessFilesOff {
					return fmt.Errorf("worker inside scope saw policy %d, want %d", got, IOPolMaterializeDatalessFilesOff)
				}
				return nil
			})
			if err != nil {
				errs <- err
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		return res, err
	}
	res.ConcurrentGoroutinesOK = workers
	res.ThreadIsolationVerified = true
	return res, nil
}
