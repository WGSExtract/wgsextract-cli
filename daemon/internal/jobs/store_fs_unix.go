//go:build !windows

package jobs

import (
	"fmt"
	"os"
	"syscall"
)

func openRegularNoFollowInRoot(root *os.Root, name string, flag int, perm os.FileMode) (*os.File, os.FileInfo, error) {
	openFlags := flag | syscall.O_NOFOLLOW
	if flag&(os.O_WRONLY|os.O_RDWR) == 0 {
		// Prevent blocking on a FIFO inside the jobs directory.
		openFlags |= syscall.O_NONBLOCK
	}
	f, err := root.OpenFile(name, openFlags, perm)
	if err != nil {
		return nil, nil, err
	}
	info, serr := f.Stat()
	if serr != nil {
		_ = f.Close()
		return nil, nil, serr
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, nil, fmt.Errorf("store entry %s is not a regular file", name)
	}
	return f, info, nil
}

func openRegularFileReadOnly(path string, allowSymlink bool) (*os.File, error) {
	flags := os.O_RDONLY | syscall.O_NONBLOCK
	if !allowSymlink {
		flags |= syscall.O_NOFOLLOW
	}
	return os.OpenFile(path, flags, 0)
}
