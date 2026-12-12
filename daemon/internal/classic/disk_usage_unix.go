//go:build !windows

package classic

import (
	"fmt"
	"os"
	"syscall"
)

func countInodeSize(info os.FileInfo, seenInodes map[string]struct{}) int64 {
	if st, ok := info.Sys().(*syscall.Stat_t); ok && st != nil {
		if uint64(st.Nlink) > 1 && uint64(st.Ino) != 0 {
			key := fmt.Sprintf("%d:%d", uint64(st.Dev), uint64(st.Ino))
			if _, exists := seenInodes[key]; exists {
				return 0
			}
			seenInodes[key] = struct{}{}
		}
	}
	size := info.Size()
	if size < 0 {
		return 0
	}
	return size
}
