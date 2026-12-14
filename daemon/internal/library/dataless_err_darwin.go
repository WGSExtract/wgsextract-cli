//go:build darwin

package library

import (
	"errors"
	"syscall"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func isDatalessReadRefused(err error) bool {
	if err == nil {
		return false
	}
	return errors.Is(err, confined.ErrOnlineOnly) || errors.Is(err, syscall.EDEADLK)
}
