//go:build windows

package library

import (
	"fmt"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

var (
	modKernel32LibraryDisk = syscall.NewLazyDLL("kernel32.dll")
	procGetDiskFreeSpaceEx = modKernel32LibraryDisk.NewProc("GetDiskFreeSpaceExW")
)

type platformVolumeLookup struct{}

func newPlatformVolumeLookup() *platformVolumeLookup {
	return &platformVolumeLookup{}
}

func (l *platformVolumeLookup) usage(path string, meta confined.FileMeta) (volumeUsage, error) {
	ptr, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return volumeUsage{}, err
	}
	var freeBytesAvailable uint64
	var totalBytes uint64
	var totalFreeBytes uint64
	r1, _, callErr := procGetDiskFreeSpaceEx.Call(
		uintptr(unsafe.Pointer(ptr)),
		uintptr(unsafe.Pointer(&freeBytesAvailable)),
		uintptr(unsafe.Pointer(&totalBytes)),
		uintptr(unsafe.Pointer(&totalFreeBytes)),
	)
	if r1 == 0 {
		if callErr != nil && callErr != syscall.Errno(0) {
			return volumeUsage{}, callErr
		}
		return volumeUsage{}, syscall.EINVAL
	}
	volKey := fmt.Sprintf("device:%d", meta.Dev)
	if meta.Dev == 0 {
		volKey = "volume:" + strings.ToLower(filepath.VolumeName(path))
	}
	return volumeUsage{
		VolumeKey:  volKey,
		FreeBytes:  clampUint64ToInt64(freeBytesAvailable),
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
