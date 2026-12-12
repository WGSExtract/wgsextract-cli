//go:build windows

package dataless

import (
	"context"
	"errors"
	"syscall"
	"unsafe"
)

func withThreadPolicy(_ int32, fn func() error) error {
	return fn()
}

func isOnlineOnlyPath(_ context.Context, filePath string) (bool, error) {
	ptr, err := syscall.UTF16PtrFromString(filePath)
	if err != nil {
		return true, nil
	}
	var data syscall.Win32FileAttributeData
	// GetFileAttributesExW reads only directory metadata, never hydrating OneDrive placeholders.
	if err := syscall.GetFileAttributesEx(ptr, syscall.GetFileExInfoStandard, (*byte)(unsafe.Pointer(&data))); err != nil {
		if errors.Is(err, syscall.ERROR_FILE_NOT_FOUND) || errors.Is(err, syscall.ERROR_PATH_NOT_FOUND) {
			return false, nil
		}
		// Fail closed on Windows so an unreadable attribute probe never triggers a silent recall.
		return true, nil
	}
	return IsWindowsCloudOfflineAttributes(data.FileAttributes), nil
}

func probePlatform(goos, goarch string) (ProbeResult, error) {
	return ProbeResult{
		GOOS:      goos,
		GOARCH:    goarch,
		Supported: false,
	}, nil
}
