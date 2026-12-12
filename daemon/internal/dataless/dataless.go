package dataless

import "runtime"

// Darwin <sys/resource.h> constants matching src/wgsextract_cli/core/dataless_io.py.
const (
	IOPolTypeVFSMaterializeDatalessFiles int32 = 3
	IOPolScopeThread                     int32 = 1

	IOPolMaterializeDatalessFilesDefault int32 = 0
	IOPolMaterializeDatalessFilesOff     int32 = 1
	IOPolMaterializeDatalessFilesOn      int32 = 2
)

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
	return withThreadPolicy(IOPolMaterializeDatalessFilesOff, fn)
}

// WithoutRecall prevents macOS from recalling/materializing cloud dataless files
// on the calling goroutine's pinned OS thread while fn executes.
func WithoutRecall(fn func() error) error {
	return WithoutMaterialization(fn)
}

// WithMaterialization explicitly allows dataless file materialization on the
// calling goroutine's pinned OS thread while fn executes.
func WithMaterialization(fn func() error) error {
	return withThreadPolicy(IOPolMaterializeDatalessFilesOn, fn)
}

// Probe exercises getiopolicy_np + setiopolicy_np(OFF) + restore + concurrent goroutine isolation.
func Probe() (ProbeResult, error) {
	return probePlatform(runtime.GOOS, runtime.GOARCH)
}
