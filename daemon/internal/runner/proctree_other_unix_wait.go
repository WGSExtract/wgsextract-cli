//go:build !linux && !darwin && !windows

package runner

import "errors"

func waitDirectChildWithoutReap(_ int) error {
	return errors.ErrUnsupported
}
