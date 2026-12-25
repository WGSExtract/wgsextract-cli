//go:build windows && (386 || arm)

package winjob

// On 32-bit Windows, MSVC #pragma pack(8) aligns IO_COUNTERS (which contains
// ULONGLONG fields) on an 8-byte boundary inside JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
// inserting 4 bytes of padding after the 44-byte JOBOBJECT_BASIC_LIMIT_INFORMATION
// (total 112 bytes). Go's 32-bit compilers align uint64 to 4 bytes, so we add
// explicit padding to match the Windows kernel ABI.
type winJobObjectBasicLimitPad [4]byte

const (
	expectedWinJobObjectExtendedLimitInfoSize = 112
	expectedWinJobObjectIoInfoOffset          = 48
)
