//go:build !darwin && !windows

package dataless

import "context"

func withThreadPolicy(_ int32, fn func() error) error {
	return fn()
}

func isOnlineOnlyPath(_ context.Context, _ string) (bool, error) {
	return false, nil
}

func probePlatform(goos, goarch string) (ProbeResult, error) {
	return ProbeResult{
		GOOS:      goos,
		GOARCH:    goarch,
		Supported: false,
	}, nil
}
