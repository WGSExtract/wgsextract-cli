//go:build !windows

package server

import (
	"errors"
	"os"
	"syscall"
)

func openPartialSaveFile(partial string, browser bool) (*os.File, error) {
	flags := os.O_WRONLY | os.O_CREATE | os.O_EXCL
	if browser {
		flags |= syscall.O_NOFOLLOW
	}
	return os.OpenFile(partial, flags, 0o600)
}

func isLinkUnsupportedErr(err error) bool {
	return errors.Is(err, syscall.EPERM) ||
		errors.Is(err, syscall.ENOTSUP) ||
		errors.Is(err, syscall.EOPNOTSUPP) ||
		errors.Is(err, syscall.ENOSYS)
}
