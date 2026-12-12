package jobs

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

func isSingleFileName(name string) bool {
	return name != "" &&
		name != "." &&
		name != ".." &&
		!strings.ContainsAny(name, `/\`) &&
		!strings.ContainsRune(name, 0)
}

// openConfinedJobsRoot validates that directory itself is not a symlink (creating it if missing
// without following a symlink leaf), opens a pinned *os.Root handle, verifies directory identity,
// and applies 0700 permissions via fchmod on the open directory handle.
func openConfinedJobsRoot(directory string) (*os.Root, error) {
	if strings.TrimSpace(directory) == "" {
		return nil, errors.New("jobs directory is empty")
	}
	absDir, err := filepath.Abs(directory)
	if err != nil {
		return nil, err
	}
	absDir = filepath.Clean(absDir)

	linfo, err := os.Lstat(absDir)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		parent := filepath.Dir(absDir)
		if parent != absDir {
			if mkErr := os.MkdirAll(parent, privateDirMode); mkErr != nil {
				return nil, mkErr
			}
		}
		if mkErr := os.Mkdir(absDir, privateDirMode); mkErr != nil && !errors.Is(mkErr, os.ErrExist) {
			return nil, mkErr
		}
		linfo, err = os.Lstat(absDir)
		if err != nil {
			return nil, err
		}
	}
	if linfo.Mode()&os.ModeSymlink != 0 || !linfo.IsDir() {
		return nil, fmt.Errorf("jobs directory %s is not a real directory", absDir)
	}

	root, err := os.OpenRoot(absDir)
	if err != nil {
		return nil, err
	}
	dirFile, err := root.Open(".")
	if err != nil {
		_ = root.Close()
		return nil, err
	}
	finfo, serr := dirFile.Stat()
	if serr != nil {
		_ = dirFile.Close()
		_ = root.Close()
		return nil, serr
	}
	if !finfo.IsDir() || !os.SameFile(linfo, finfo) {
		_ = dirFile.Close()
		_ = root.Close()
		return nil, fmt.Errorf("jobs directory %s changed during open", absDir)
	}
	if runtime.GOOS != "windows" {
		if cerr := dirFile.Chmod(privateDirMode); cerr != nil {
			_ = dirFile.Close()
			_ = root.Close()
			return nil, cerr
		}
	}
	_ = dirFile.Close()
	return root, nil
}

func openRegularInRoot(root *os.Root, name string, flag int, perm os.FileMode) (*os.File, os.FileInfo, error) {
	if root == nil || !isSingleFileName(name) {
		return nil, nil, fmt.Errorf("invalid confined filename %q", name)
	}
	return openRegularNoFollowInRoot(root, name, flag, perm)
}

func readRegularInRoot(root *os.Root, name string) ([]byte, error) {
	f, _, err := openRegularInRoot(root, name, os.O_RDONLY, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return io.ReadAll(f)
}

func writeFileAtomicallyInRoot(root *os.Root, name string, data []byte, mode os.FileMode) error {
	if root == nil || !isSingleFileName(name) {
		return fmt.Errorf("invalid confined filename %q", name)
	}
	var suffix [6]byte
	if _, err := rand.Read(suffix[:]); err != nil {
		return err
	}
	tmp := fmt.Sprintf(".%s.%d.%s.tmp", name, os.Getpid(), hex.EncodeToString(suffix[:]))
	f, err := root.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	cleanup := func() {
		_ = root.Remove(tmp)
	}
	if _, err := f.Write(data); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		cleanup()
		return err
	}
	if runtime.GOOS != "windows" {
		if err := f.Chmod(mode); err != nil {
			_ = f.Close()
			cleanup()
			return err
		}
	}
	if err := f.Close(); err != nil {
		cleanup()
		return err
	}
	if err := root.Rename(tmp, name); err != nil {
		cleanup()
		return err
	}
	return syncRootDir(root)
}

func syncRootDir(root *os.Root) error {
	if runtime.GOOS == "windows" || root == nil {
		return nil
	}
	d, err := root.Open(".")
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func regularFileStatInRoot(root *os.Root, name string) os.FileInfo {
	if root == nil || !isSingleFileName(name) {
		return nil
	}
	info, err := root.Lstat(name)
	if err != nil || !info.Mode().IsRegular() {
		return nil
	}
	return info
}

func removeInRootIfExists(root *os.Root, name string) bool {
	if root == nil || !isSingleFileName(name) {
		return false
	}
	err := root.Remove(name)
	return err == nil || errors.Is(err, os.ErrNotExist)
}
