//go:build windows

package library

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const winVolumeNameGUID = 0x1

var (
	modKernel32LibraryDisk       = syscall.NewLazyDLL("kernel32.dll")
	procGetDiskFreeSpaceEx       = modKernel32LibraryDisk.NewProc("GetDiskFreeSpaceExW")
	procGetFinalPathNameByHandle = modKernel32LibraryDisk.NewProc("GetFinalPathNameByHandleW")
)

type platformVolumeLookup struct{}

func newPlatformVolumeLookup() *platformVolumeLookup {
	return &platformVolumeLookup{}
}

// volumeGUIDRootFromHandle resolves the exact volume GUID root (\\?\Volume{...}\) for an
// open directory handle so GetDiskFreeSpaceExW probes the verified handle's volume rather
// than re-resolving a mutable pathname.
func volumeGUIDRootFromHandle(h syscall.Handle) (string, bool) {
	buf := make([]uint16, 260)
	for {
		r1, _, _ := procGetFinalPathNameByHandle.Call(
			uintptr(h),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(len(buf)),
			uintptr(winVolumeNameGUID),
		)
		n := int(r1)
		if n == 0 {
			return "", false
		}
		if n < len(buf) {
			full := syscall.UTF16ToString(buf[:n])
			// Expected form: \\?\Volume{xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx}\...
			const pref = `\\?\Volume{`
			if !strings.HasPrefix(full, pref) {
				return "", false
			}
			end := strings.IndexByte(full[len(pref):], '}')
			if end < 0 {
				return "", false
			}
			return full[:len(pref)+end+1] + `\`, true
		}
		if n > 32768 {
			return "", false
		}
		buf = make([]uint16, n+1)
	}
}

func (l *platformVolumeLookup) usage(dirFD *os.File, path string, meta confined.FileMeta) (volumeUsage, error) {
	probeTarget := path
	volKey := fmt.Sprintf("device:%d", meta.Dev)
	if guidRoot, ok := volumeGUIDRootFromHandle(syscall.Handle(dirFD.Fd())); ok {
		probeTarget = guidRoot
		volKey = "guid:" + strings.ToLower(guidRoot)
	} else if meta.Dev == 0 {
		volKey = "volume:" + strings.ToLower(filepath.VolumeName(path))
	}

	ptr, err := syscall.UTF16PtrFromString(probeTarget)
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
