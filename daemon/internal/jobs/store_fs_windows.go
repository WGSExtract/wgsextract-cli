//go:build windows

package jobs

import (
	"errors"
	"fmt"
	"os"
)

func openRegularNoFollowInRoot(root *os.Root, name string, flag int, perm os.FileMode) (*os.File, os.FileInfo, error) {
	linfo, lerr := root.Lstat(name)
	if lerr == nil {
		if !linfo.Mode().IsRegular() {
			return nil, nil, fmt.Errorf("store entry %s is not a regular file", name)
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
	if linfo != nil && !os.SameFile(linfo, info) {
		_ = f.Close()
		return nil, nil, fmt.Errorf("store entry %s changed during open", name)
	}
	return f, info, nil
}

func openRegularFileReadOnly(path string, _ bool) (*os.File, error) {
	return os.Open(path)
}
