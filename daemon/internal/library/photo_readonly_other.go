//go:build !windows

package library

import "os"

func preparePhotoFileEdit(_ *os.File, _ string) error { return nil }
