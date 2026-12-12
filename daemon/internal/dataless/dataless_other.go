//go:build !darwin

package dataless

func withThreadPolicy(_ int32, fn func() error) error {
	return fn()
}

func probePlatform(goos, goarch string) (ProbeResult, error) {
	return ProbeResult{
		GOOS:      goos,
		GOARCH:    goarch,
		Supported: false,
	}, nil
}
