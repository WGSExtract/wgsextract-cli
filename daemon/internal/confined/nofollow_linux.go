//go:build linux

package confined

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

const linuxOPath = 0x200000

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
	fd, err := syscall.Openat(int(parent.Fd()), name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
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
	fd, err := syscall.Openat(int(parent.Fd()), name, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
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
	// O_PATH | O_NOFOLLOW opens a metadata-only handle to the entry itself without opening data,
	// without following symlinks, and without blocking on FIFOs.
	fd, err := syscall.Openat(int(parent.Fd()), name, linuxOPath|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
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
	ctimeNs := st.Ctim.Nano()
	return FileMeta{
		Dev:         uint64(st.Dev),
		Ino:         uint64(st.Ino),
		Nlink:       uint64(st.Nlink),
		Size:        st.Size,
		MtimeNs:     st.Mtim.Nano(),
		CtimeNs:     ctimeNs,
		BirthTimeNs: ctimeNs,
		IsRegular:   kind == syscall.S_IFREG,
		IsDir:       kind == syscall.S_IFDIR,
		IsSymlink:   kind == syscall.S_IFLNK,
	}
}
