//go:build !windows

package server

import "os"

func restoreSettingFolder(from, to string) error {
	return os.Rename(from, to)
}
