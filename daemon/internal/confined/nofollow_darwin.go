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

const darwinSFDataless uint32 = 0x40000000

var (
	darwinLibOnce sync.Once
	darwinLibErr  error
	darwinOpenat  func(dirfd int32, path string, flags int32, mode uint32) int32
	darwinErrPtr  func() *int32
)

func initDarwinOpenat() error {
	darwinLibOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinLibErr = fmt.Errorf("dlopen libSystem.B.dylib: %w", err)
			return
		}
		purego.RegisterLibFunc(&darwinOpenat, handle, "openat")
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

func openatDarwin(dirfd int, name string, flags int) (int, error) {
	if err := initDarwinOpenat(); err != nil {
		return -1, err
	}
	for {
		fd := darwinOpenat(int32(dirfd), name, int32(flags), 0)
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
