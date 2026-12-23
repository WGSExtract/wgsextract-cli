package confined

import (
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
