//go:build windows

package winjob

import "unsafe"

// Compile-time ABI layout guards: cross-compiling with GOARCH=386 and GOARCH=amd64
// will fail immediately if struct alignment drifts from winnt.h / tlhelp32.h.
const (
	_ uint = expectedWinJobObjectExtendedLimitInfoSize - uint(unsafe.Sizeof(winJobObjectExtendedLimitInfo{}))
	_ uint = uint(unsafe.Sizeof(winJobObjectExtendedLimitInfo{})) - expectedWinJobObjectExtendedLimitInfoSize
	_ uint = expectedWinJobObjectIoInfoOffset - uint(unsafe.Offsetof(winJobObjectExtendedLimitInfo{}.IoInfo))
	_ uint = uint(unsafe.Offsetof(winJobObjectExtendedLimitInfo{}.IoInfo)) - expectedWinJobObjectIoInfoOffset
	_ uint = 28 - uint(unsafe.Sizeof(winThreadEntry32{}))
	_ uint = uint(unsafe.Sizeof(winThreadEntry32{})) - 28
)
