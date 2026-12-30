package main

import (
	"os"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
)

// Desktop and CLI jobs must publish leases in the same directory. Remember
// only directories created by this desktop session, not a user's existing
// state directory. Cleanup runs after the job manager has released its leases.
func prepareDesktopJobActivity() func() {
	var created []func()
	mkdir := func(path string) {
		parent, err := confined.OpenDirNoFollow(filepath.Dir(path))
		if err != nil {
			return
		}
		name := filepath.Base(path)
		child, err := confined.CreateDirChildNoFollow(parent, name, 0o700)
		if err != nil {
			parent.Close()
			return
		}
		original, err := confined.FileHandleMeta(child)
		if err != nil || !original.IsDir || original.IsSymlink || !original.ObjectID().Valid() {
			child.Close()
			parent.Close()
			return
		}
		created = append(created, func() {
			defer parent.Close()
			defer child.Close()
			_ = confined.RemoveSameDirChildNoFollow(parent, name, original)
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
		created = nil
	}
}
