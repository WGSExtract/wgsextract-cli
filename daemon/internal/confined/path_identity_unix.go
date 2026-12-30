//go:build darwin || linux

package confined

import (
	"os"
	"syscall"
)

// POSIX has no drive-root exception to the complete-ID requirement.
func sameVolumeRoot(_, _ *os.File) bool { return false }

func pathMeta(path string, follow bool) (FileMeta, error) {
	var st syscall.Stat_t
	stat := syscall.Lstat
	if follow {
		stat = syscall.Stat
	}
	if err := stat(path, &st); err != nil {
		return FileMeta{}, err
	}
	return metaFromStat(&st), nil
}
