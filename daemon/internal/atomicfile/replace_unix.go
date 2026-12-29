//go:build !windows

package atomicfile

import "os"

// Replace atomically renames a completed temporary file over its destination.
// The caller is responsible for syncing the file and its parent directory.
func Replace(source, target string) error {
	return os.Rename(source, target)
}
