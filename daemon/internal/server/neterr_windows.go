//go:build windows

package server

import (
	"errors"
	"syscall"
)

const (
	wsaeAcces        syscall.Errno = 10013
	wsaeAfNoSupport  syscall.Errno = 10047
	wsaeAddrInUse    syscall.Errno = 10048
	wsaeAddrNotAvail syscall.Errno = 10049
)

func isAddressFallbackErr(err error) bool {
	return errors.Is(err, wsaeAfNoSupport) || errors.Is(err, wsaeAddrNotAvail)
}

func isPortRetryErr(err error) bool {
	return errors.Is(err, wsaeAddrInUse) || errors.Is(err, wsaeAcces)
}
