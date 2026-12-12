//go:build darwin

package confined

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"

	"github.com/ebitengine/purego"
)

const (
	darwinSFDataless  uint32 = 0x40000000
	darwinATRemoveDir int32  = 0x80
)

var (
	darwinLibOnce  sync.Once
	darwinLibErr   error
	darwinOpenat   func(dirfd int32, path string, flags int32, mode uint32) int32
	darwinRenameat func(olddirfd int32, oldpath string, newdirfd int32, newpath string) int32
	darwinUnlinkat func(dirfd int32, path string, flags int32) int32
	darwinMkdirat  func(dirfd int32, path string, mode uint32) int32
	darwinErrPtr   func() *int32
)

func initDarwinOpenat() error {
	darwinLibOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinLibErr = fmt.Errorf("dlopen libSystem.B.dylib: %w", err)
			return
		}
		purego.RegisterLibFunc(&darwinOpenat, handle, "openat")
		purego.RegisterLibFunc(&darwinRenameat, handle, "renameat")
		purego.RegisterLibFunc(&darwinUnlinkat, handle, "unlinkat")
		purego.RegisterLibFunc(&darwinMkdirat, handle, "mkdirat")
		purego.RegisterLibFunc(&darwinErrPtr, handle, "__error")
	})
	return darwinLibErr
}

func darwinErrno() error {
	if darwinErrPtr == nil {
		return syscall.EIO
	}
	p := darwinErrPtr()
	if p == nil {
		return syscall.EIO
	}
	return syscall.Errno(*p)
}

func openatDarwinMode(dirfd int, name string, flags int, mode uint32) (int, error) {
	if err := initDarwinOpenat(); err != nil {
		return -1, err
	}
	for {
		fd := darwinOpenat(int32(dirfd), name, int32(flags), mode)
		if fd >= 0 {
			return int(fd), nil
		}
		err := darwinErrno()
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return -1, err
	}
}

func openatDarwin(dirfd int, name string, flags int) (int, error) {
	return openatDarwinMode(dirfd, name, flags, 0)
}

func renameatDarwin(olddirfd int, oldname string, newdirfd int, newname string) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	for {
		rc := darwinRenameat(int32(olddirfd), oldname, int32(newdirfd), newname)
		if rc == 0 {
			return nil
		}
		err := darwinErrno()
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return err
	}
}

func unlinkatDarwin(dirfd int, name string, flags int32) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	for {
		rc := darwinUnlinkat(int32(dirfd), name, flags)
		if rc == 0 {
			return nil
		}
		err := darwinErrno()
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return err
	}
}

func mkdiratDarwin(dirfd int, name string, mode uint32) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	for {
		rc := darwinMkdirat(int32(dirfd), name, mode)
		if rc == 0 {
			return nil
		}
		err := darwinErrno()
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return err
	}
}

func openDirNoFollow(absDir string) (*os.File, error) {
	cleaned := filepath.Clean(absDir)
	if !filepath.IsAbs(cleaned) || strings.ContainsRune(cleaned, 0) {
		return nil, ErrOutsideRoot
	}
	fd, err := syscall.Open("/", syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	cur := os.NewFile(uintptr(fd), "/")
	if cleaned == "/" {
		return cur, nil
	}
	for _, seg := range strings.Split(strings.TrimPrefix(cleaned, "/"), "/") {
		if seg == "" || seg == "." || seg == ".." {
			_ = cur.Close()
			return nil, ErrOutsideRoot
		}
		next, oerr := openChildDirNoFollow(cur, seg)
		_ = cur.Close()
		if oerr != nil {
			return nil, oerr
		}
		cur = next
	}
	return cur, nil
}

func openChildDirNoFollow(parent *os.File, name string) (*os.File, error) {
	fd, err := openatDarwin(int(parent.Fd()), name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC)
	if err != nil {
		if errors.Is(err, syscall.ELOOP) {
			return nil, ErrSymlink
		}
		if errors.Is(err, syscall.ENOTDIR) {
			if meta, serr := statChildNoFollow(parent, name); serr == nil && meta.IsSymlink {
				return nil, ErrSymlink
			}
		}
		if errors.Is(err, syscall.ENOENT) {
			return nil, os.ErrNotExist
		}
		return nil, err
	}
	return os.NewFile(uintptr(fd), filepath.Join(parent.Name(), name)), nil
}

func openChildFileNoFollow(parent *os.File, name string, _ bool) (*os.File, error) {
	fd, err := openatDarwin(int(parent.Fd()), name, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC)
	if err != nil {
		if errors.Is(err, syscall.ELOOP) {
			return nil, ErrSymlink
		}
		if errors.Is(err, syscall.ENOENT) {
			return nil, os.ErrNotExist
		}
		return nil, err
	}
	return os.NewFile(uintptr(fd), filepath.Join(parent.Name(), name)), nil
}

func statChildNoFollow(parent *os.File, name string) (FileMeta, error) {
	// O_EVTONLY | O_SYMLINK opens a metadata-only vnode descriptor without following symlinks,
	// without materializing dataless cloud files, and without blocking on FIFOs.
	fd, err := openatDarwin(int(parent.Fd()), name, syscall.O_EVTONLY|syscall.O_SYMLINK|syscall.O_CLOEXEC)
	if err != nil {
		if errors.Is(err, syscall.ENOENT) {
			return FileMeta{}, os.ErrNotExist
		}
		return FileMeta{}, err
	}
	defer syscall.Close(fd)
	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil {
		return FileMeta{}, err
	}
	return metaFromStat(&st), nil
}

func fileHandleMeta(f *os.File) (FileMeta, error) {
	var st syscall.Stat_t
	if err := syscall.Fstat(int(f.Fd()), &st); err != nil {
		return FileMeta{}, err
	}
	return metaFromStat(&st), nil
}

func metaFromStat(st *syscall.Stat_t) FileMeta {
	kind := st.Mode & syscall.S_IFMT
	isReg := kind == syscall.S_IFREG
	ctimeNs := st.Ctimespec.Nano()
	return FileMeta{
		Dev:          uint64(st.Dev),
		Ino:          uint64(st.Ino),
		Nlink:        uint64(st.Nlink),
		Size:         st.Size,
		MtimeNs:      st.Mtimespec.Nano(),
		CtimeNs:      ctimeNs,
		BirthTimeNs:  ctimeNs,
		IsRegular:    isReg,
		IsDir:        kind == syscall.S_IFDIR,
		IsSymlink:    kind == syscall.S_IFLNK,
		IsOnlineOnly: isReg && (st.Flags&darwinSFDataless) != 0,
	}
}

func writeFileAtomicInDir(parent *os.File, name string, data []byte, perm os.FileMode) error {
	dirFD := int(parent.Fd())
	var tmpName string
	var tmpFD int
	var err error
	for attempt := 0; attempt < 8; attempt++ {
		tmpName, err = randomTempChildName()
		if err != nil {
			return err
		}
		tmpFD, err = openatDarwinMode(
			dirFD,
			tmpName,
			syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
			uint32(perm&0o777),
		)
		if err == nil {
			break
		}
		if !errors.Is(err, syscall.EEXIST) {
			return err
		}
	}
	if err != nil {
		return err
	}
	tmpFile := os.NewFile(uintptr(tmpFD), filepath.Join(parent.Name(), tmpName))
	cleanup := func() {
		_ = unlinkatDarwin(dirFD, tmpName, 0)
	}
	if err := tmpFile.Chmod(perm & 0o777); err != nil {
		_ = tmpFile.Close()
		cleanup()
		return err
	}
	if _, err := tmpFile.Write(data); err != nil {
		_ = tmpFile.Close()
		cleanup()
		return err
	}
	if err := tmpFile.Sync(); err != nil {
		_ = tmpFile.Close()
		cleanup()
		return err
	}
	if err := tmpFile.Close(); err != nil {
		cleanup()
		return err
	}
	if meta, serr := statChildNoFollow(parent, name); serr == nil {
		if meta.IsSymlink {
			cleanup()
			return ErrSymlink
		}
		if !meta.IsRegular {
			cleanup()
			return ErrNotRegular
		}
		if meta.IsOnlineOnly {
			cleanup()
			return ErrOnlineOnly
		}
	} else if !errors.Is(serr, os.ErrNotExist) {
		cleanup()
		return serr
	}
	if err := renameatDarwin(dirFD, tmpName, dirFD, name); err != nil {
		cleanup()
		return err
	}
	_ = parent.Sync()
	return nil
}

func unlinkChildNoFollow(parent *os.File, name string) error {
	err := unlinkatDarwin(int(parent.Fd()), name, 0)
	if errors.Is(err, syscall.ENOENT) {
		return os.ErrNotExist
	}
	return err
}

func mkdirChildNoFollow(parent *os.File, name string, perm os.FileMode) error {
	err := mkdiratDarwin(int(parent.Fd()), name, uint32(perm&0o777))
	if errors.Is(err, syscall.EEXIST) {
		return os.ErrExist
	}
	return err
}

func removeDirChildNoFollow(parent *os.File, name string) error {
	err := unlinkatDarwin(int(parent.Fd()), name, darwinATRemoveDir)
	if errors.Is(err, syscall.ENOENT) {
		return os.ErrNotExist
	}
	return err
}
