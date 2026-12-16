//go:build windows && (amd64 || arm64)

package runner

// On 64-bit Windows, JOBOBJECT_BASIC_LIMIT_INFORMATION is 64 bytes (already
// 8-byte aligned), so IO_COUNTERS immediately follows at offset 64 and
// JOBOBJECT_EXTENDED_LIMIT_INFORMATION is 144 bytes total.
type winJobObjectBasicLimitPad [0]byte

const (
	expectedWinJobObjectExtendedLimitInfoSize = 144
	expectedWinJobObjectIoInfoOffset          = 64
)
