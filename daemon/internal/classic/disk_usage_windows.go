//go:build windows

package classic

import "os"

func countInodeSize(info os.FileInfo, _ map[string]struct{}) int64 {
	size := info.Size()
	if size < 0 {
		return 0
	}
	return size
}
