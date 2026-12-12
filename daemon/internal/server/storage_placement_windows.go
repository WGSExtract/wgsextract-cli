//go:build windows

package server

import (
	"context"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"
)

var procGetDriveTypeW = serverKernel32.NewProc("GetDriveTypeW")

func isWindowsRemoteDrive(root string) bool {
	if root == "" {
		return false
	}
	ptr, err := syscall.UTF16PtrFromString(root)
	if err != nil {
		return false
	}
	r1, _, _ := procGetDriveTypeW.Call(uintptr(unsafe.Pointer(ptr)))
	return uint32(r1) == 4 // DRIVE_REMOTE
}

func classifyStoragePathsPlatform(_ context.Context, paths []string) ([]string, error) {
	out := make([]string, len(paths))
	for i, raw := range paths {
		expanded := expandHomePath(raw)
		abs, err := filepath.Abs(expanded)
		if err != nil {
			abs = expanded
		}
		cleaned := filepath.Clean(abs)
		vol := filepath.VolumeName(cleaned)
		volLower := strings.ToLower(vol)
		unc := strings.HasPrefix(volLower, `\\?\unc\`) ||
			(strings.HasPrefix(volLower, `\\`) && !strings.HasPrefix(volLower, `\\?\`) && !strings.HasPrefix(volLower, `\\.\`))

		rest := strings.TrimPrefix(cleaned, vol)
		rest = strings.TrimLeft(rest, `\/`)
		var parts []string
		if unc {
			if idx := strings.LastIndex(vol, `\`); idx >= 0 && idx+1 < len(vol) {
				parts = append(parts, vol[idx+1:])
			}
		}
		if rest != "" {
			parts = append(parts, strings.Split(strings.ReplaceAll(rest, "/", `\`), `\`)...)
		}
		if isCloudPathParts(parts) {
			out[i] = "cloud"
			continue
		}
		if unc {
			out[i] = "network"
			continue
		}
		if len(vol) == 2 && vol[1] == ':' && isWindowsRemoteDrive(vol+`\`) {
			out[i] = "network"
		}
	}
	return out, nil
}
