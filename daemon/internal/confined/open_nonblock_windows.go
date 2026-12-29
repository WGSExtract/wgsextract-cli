//go:build windows

package confined

import (
	"os"
)

const nonBlockingReadFlag = 0

// OpenRegularReadOnlyNonBlocking verifies filePath is a regular disk file without blocking
// on pipes/devices, opens it read-only, and re-verifies the open handle via GetFileType.
func OpenRegularReadOnlyNonBlocking(filePath string) (*os.File, os.FileInfo, error) {
	preInfo, err := os.Stat(filePath)
	if err != nil {
		return nil, nil, err
	}
	if !preInfo.Mode().IsRegular() {
		return nil, nil, ErrNotRegular
	}
	f, err := os.Open(filePath)
	if err != nil {
		return nil, nil, err
	}
	meta, err := FileHandleMeta(f)
	if err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	if !meta.IsRegular {
		_ = f.Close()
		return nil, nil, ErrNotRegular
	}
	info, err := f.Stat()
	if err != nil {
		_ = f.Close()
		return nil, nil, err
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, nil, ErrNotRegular
	}
	return f, info, nil
}
