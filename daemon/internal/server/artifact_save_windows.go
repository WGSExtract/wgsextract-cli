//go:build windows

package server

import (
	"errors"
	"os"
	"syscall"
)

func openPartialSaveFile(partial string, _ bool) (*os.File, error) {
	return os.OpenFile(partial, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
}

func isLinkUnsupportedErr(err error) bool {
	return errors.Is(err, syscall.Errno(50)) || // ERROR_NOT_SUPPORTED
		errors.Is(err, syscall.Errno(1)) || // ERROR_INVALID_FUNCTION
		errors.Is(err, syscall.EPERM)
}
