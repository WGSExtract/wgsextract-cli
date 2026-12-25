//go:build windows

package jobs

import (
	"errors"
	"fmt"
	"os"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func openRegularNoFollowInRoot(root *os.Root, name string, flag int, perm os.FileMode) (*os.File, os.FileInfo, error) {
	var before confined.ObjectID
	linfo, lerr := root.Lstat(name)
	if lerr == nil {
		if !linfo.Mode().IsRegular() {
			return nil, nil, fmt.Errorf("store entry %s is not a regular file", name)
		}
		parent, err := root.Open(".")
		if err != nil {
			return nil, nil, err
		}
		meta, err := confined.StatChildNoFollow(parent, name)
		_ = parent.Close()
		if err != nil {
			return nil, nil, err
		}
		if !meta.IsRegular {
			return nil, nil, fmt.Errorf("store entry %s is not a regular file", name)
		}
		if before = meta.ObjectID(); !before.Valid() {
			return nil, nil, fmt.Errorf("cannot verify store entry %s: %w", name, confined.ErrUnknownIdentity)
		}
	} else if !errors.Is(lerr, os.ErrNotExist) {
		return nil, nil, lerr
	}
	f, err := root.OpenFile(name, flag, perm)
	if err != nil {
		return nil, nil, err
	}
	info, serr := f.Stat()
	if serr != nil {
		_ = f.Close()
		return nil, nil, serr
	}
	if !info.Mode().IsRegular() {
		_ = f.Close()
		return nil, nil, fmt.Errorf("store entry %s is not a regular file", name)
	}
	if before.Valid() {
		meta, err := confined.FileHandleMeta(f)
		if err != nil || !meta.ObjectID().Valid() {
			_ = f.Close()
			if err == nil {
				err = confined.ErrUnknownIdentity
			}
			return nil, nil, fmt.Errorf("cannot verify store entry %s: %w", name, err)
		}
		if meta.ObjectID() != before {
			_ = f.Close()
			return nil, nil, fmt.Errorf("store entry %s changed during open", name)
		}
	}
	return f, info, nil
}

func openRegularFileReadOnly(path string, _ bool) (*os.File, error) {
	return os.Open(path)
}
