package main

import (
	"os"
	"path/filepath"
	"syscall"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

// Desktop and CLI jobs must publish leases in the same directory. Remember
// only directories created by this desktop session, not a user's existing
// state directory. Cleanup runs after the job manager has released its leases.
func prepareDesktopJobActivity() func() {
	var created []func()
	mkdir := func(path string) {
		if err := os.Mkdir(path, 0o700); err != nil {
			return // Existing, or unavailable: admission still does its own checks.
		}
		original, err := os.Lstat(path)
		if err != nil || !original.IsDir() {
			return
		}
		created = append(created, func() {
			if current, err := os.Lstat(path); err == nil && os.SameFile(original, current) {
				// Directory-only and atomic: never unlink a file or another server's lease.
				_ = syscall.Rmdir(path)
			}
		})
	}
	if state := jobs.UserStateDir(); state != "" {
		if home, err := os.UserHomeDir(); err == nil && filepath.Dir(state) == filepath.Join(home, ".local", "state") {
			mkdir(filepath.Join(home, ".local"))
			mkdir(filepath.Dir(state))
		}
		mkdir(state)
		mkdir(jobs.DefaultServerActivityDir())
	}
	return func() {
		for i := len(created) - 1; i >= 0; i-- {
			created[i]()
		}
	}
}
