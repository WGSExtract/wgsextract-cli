package confined

import (
	"encoding/binary"
	"syscall"
	"testing"
)

func TestWindowsFileIDUnsupportedUsesCompleteLegacyIndex(t *testing.T) {
	for _, tc := range []struct {
		code        syscall.Errno
		unavailable bool
	}{
		{1, false}, {50, false}, {87, false}, {5, true}, {32, true}, {0, true},
	} {
		dev, ino, full, unavailable := (fileIdInfo{}).identity(17, 9223372036854775809, false, tc.code)
		if dev != 17 || ino != 9223372036854775809 || full != "" || unavailable != tc.unavailable {
			t.Errorf("FileIdInfo error %d: got (%d,%d,%q,unavailable=%v), want (17,9223372036854775809,empty,unavailable=%v)", tc.code, dev, ino, full, unavailable, tc.unavailable)
		}
	}
}

func TestWindowsFileIDKeepsNTFSIndexAndFullReFSIdentity(t *testing.T) {
	const highBit = 9223372036854775809
	id := fileIdInfo{VolumeSerialNumber: 14007595053694415887}
	binary.LittleEndian.PutUint64(id.FileId[:8], highBit)
	for _, tc := range []struct {
		upper, index, wantIndex uint64
		wantFull                string
	}{
		{0, highBit, highBit, ""},
		{0, 42, highBit, ""},
		{1, 42, 42, "27670116110564327425"},
	} {
		binary.LittleEndian.PutUint64(id.FileId[8:], tc.upper)
		dev, ino, full, unavailable := id.identity(17, tc.index, true, syscall.Errno(5))
		if dev != id.VolumeSerialNumber || ino != tc.wantIndex || full != tc.wantFull || unavailable {
			t.Errorf("upper=%d index=%d: got (%d,%d,%q,unavailable=%v), want (%d,%d,%q,false)", tc.upper, tc.index, dev, ino, full, unavailable, id.VolumeSerialNumber, tc.wantIndex, tc.wantFull)
		}
	}
}
