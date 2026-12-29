//go:build !linux

package library

import "context"

func mountedFilesystemRoot(ctx context.Context, path string) bool {
	// The Darwin classifier lists mounted volumes. Windows drive roots are
	// handled by filepath.Dir and mounted-volume junctions are never followed.
	storage, err := NewStorageClassifier(ctx)
	return err == nil && storage.mounts[path] != ""
}
