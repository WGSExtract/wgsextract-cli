package confined

import (
	"encoding/binary"
	"strings"
	"unicode/utf16"
)

// Decode the stored substitute name without filesystem normalization or lookups.
func reparseLinkHintTarget(data []byte) string {
	if len(data) < 16 {
		return ""
	}
	end := 8 + int(binary.LittleEndian.Uint16(data[4:6]))
	if end > len(data) {
		return ""
	}
	start := 16
	switch binary.LittleEndian.Uint32(data[:4]) {
	case winReparseTagSymlink:
		if end < 20 || binary.LittleEndian.Uint32(data[16:20])&1 != 0 {
			return ""
		}
		start = 20
	case winReparseTagMountPoint:
	default:
		return ""
	}
	offset := int(binary.LittleEndian.Uint16(data[8:10]))
	length := int(binary.LittleEndian.Uint16(data[10:12]))
	if offset%2 != 0 || length%2 != 0 || start+offset+length > end {
		return ""
	}
	raw := data[start+offset : start+offset+length]
	units := make([]uint16, len(raw)/2)
	for i := range units {
		units[i] = binary.LittleEndian.Uint16(raw[i*2:])
	}
	target := strings.TrimPrefix(string(utf16.Decode(units)), `\??\`)
	// UNC, relative, device and volume-GUID targets get no suggested target path.
	if len(target) < 3 || !isASCIIAlpha(target[0]) || target[1] != ':' ||
		(target[2] != '\\' && target[2] != '/') || strings.ContainsRune(target, 0) {
		return ""
	}
	return target
}
