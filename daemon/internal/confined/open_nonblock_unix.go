//go:build !windows

package confined

import (
	"os"
	"syscall"
)

const nonBlockingReadFlag = syscall.O_NONBLOCK

// OpenRegularReadOnlyNonBlocking opens filePath without blocking on FIFOs/named pipes,
// verifies via fstat on the open descriptor that it is a regular file, and returns it.
func OpenRegularReadOnlyNonBlocking(filePath string) (*os.File, os.FileInfo, error) {
	f, err := os.OpenFile(filePath, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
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
