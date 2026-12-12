//go:build windows

package server

import (
	"os"
	"syscall"
	"unsafe"
)

var (
	serverKernel32          = syscall.NewLazyDLL("kernel32.dll")
	procGetDiskFreeSpaceExW = serverKernel32.NewProc("GetDiskFreeSpaceExW")
)

func statIdentity(info os.FileInfo) FileIdentity {
	ns := info.ModTime().UnixNano()
	return FileIdentity{
		Size:      info.Size(),
		MtimeNs:   ns,
		CtimeNs:   ns,
		IsRegular: info.Mode().IsRegular(),
	}
}

func freeDiskBytes(dir string) (uint64, bool) {
	if dir == "" {
		return 0, false
	}
	ptr, err := syscall.UTF16PtrFromString(dir)
	if err != nil {
		return 0, false
	}
	var freeBytesAvailable uint64
	r1, _, _ := procGetDiskFreeSpaceExW.Call(
		uintptr(unsafe.Pointer(ptr)),
		uintptr(unsafe.Pointer(&freeBytesAvailable)),
		0,
		0,
	)
	if r1 == 0 {
		return 0, false
	}
	return freeBytesAvailable, true
}
