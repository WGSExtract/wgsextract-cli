//go:build windows

package library

import (
	"errors"
	"os"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Called only for the exact uploaded photo selected for replacement or removal.
func preparePhotoFileEdit(parent *os.File, name string) error {
	meta, err := confined.StatChildNoFollow(parent, name)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if meta.Mode.Perm()&0o200 != 0 {
		return nil
	}
	_, err = confined.RepairReadOnlyFileInDir(parent, name, nil)
	return err
}
