//go:build windows

package winjob

import (
	"testing"
	"unsafe"
)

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

func TestWinJobObjectExtendedLimitInfoLayout(t *testing.T) {
	var info winJobObjectExtendedLimitInfo
	if got := unsafe.Sizeof(info); got != expectedWinJobObjectExtendedLimitInfoSize {
		t.Fatalf("sizeof(winJobObjectExtendedLimitInfo) = %d, want %d", got, expectedWinJobObjectExtendedLimitInfoSize)
	}
	if got := unsafe.Offsetof(info.IoInfo); got != expectedWinJobObjectIoInfoOffset {
		t.Fatalf("offsetof(winJobObjectExtendedLimitInfo.IoInfo) = %d, want %d", got, expectedWinJobObjectIoInfoOffset)
	}
	var te winThreadEntry32
	if got := unsafe.Sizeof(te); got != 28 {
		t.Fatalf("sizeof(winThreadEntry32) = %d, want 28", got)
	}
}
