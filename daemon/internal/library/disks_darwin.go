//go:build darwin

package library

import (
	"fmt"
	"syscall"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

type platformVolumeLookup struct{}

func newPlatformVolumeLookup() *platformVolumeLookup {
	return &platformVolumeLookup{}
}

func (l *platformVolumeLookup) usage(path string, meta confined.FileMeta) (volumeUsage, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(path, &st); err != nil {
		return volumeUsage{}, err
	}
	bsize := uint64(st.Bsize)
	freeBytes := uint64(st.Bavail) * bsize
	totalBytes := uint64(st.Blocks) * bsize

	return volumeUsage{
		VolumeKey:  fmt.Sprintf("device:%d", meta.Dev),
		FreeBytes:  clampUint64ToInt64(freeBytes),
		TotalBytes: clampUint64ToInt64(totalBytes),
	}, nil
}

func clampUint64ToInt64(v uint64) int64 {
	const maxInt64 = 1<<63 - 1
	if v > maxInt64 {
		return maxInt64
	}
	return int64(v)
}
