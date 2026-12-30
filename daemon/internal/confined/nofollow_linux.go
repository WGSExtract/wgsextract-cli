//go:build linux

package confined

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"
)

const (
	linuxOPath       = 0x200000
	linuxATRemoveDir = 0x200
)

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
		Mode:        os.FileMode(st.Mode & 0o777),
		IsRegular:   kind == syscall.S_IFREG,
		IsDir:       kind == syscall.S_IFDIR,
		IsSymlink:   kind == syscall.S_IFLNK,
	}
}

func createChildFileExclusiveNoFollow(parent *os.File, name string, perm os.FileMode) (*os.File, error) {
	fd, err := syscall.Openat(
		int(parent.Fd()),
		name,
		syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
		uint32(perm&0o777),
	)
	if err != nil {
		if errors.Is(err, syscall.EEXIST) {
			return nil, os.ErrExist
		}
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

func writeFileAtomicInDir(parent *os.File, name string, data []byte, createPerm os.FileMode, chmodPerm *os.FileMode) error {
	dirFD := int(parent.Fd())
	var tmpName string
	var tmpFD int
	var err error
	for attempt := 0; attempt < 8; attempt++ {
		tmpName, err = randomTempChildName()
		if err != nil {
			return err
		}
		tmpFD, err = syscall.Openat(
			dirFD,
			tmpName,
			syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
			uint32(createPerm&0o777),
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
		_ = syscall.Unlinkat(dirFD, tmpName)
	}
	if chmodPerm != nil {
		if err := tmpFile.Chmod(*chmodPerm & 0o777); err != nil {
			_ = tmpFile.Close()
			cleanup()
			return err
		}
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
	// Re-check target right before atomic rename so a concurrent symlink swap is refused.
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
	if err := syscall.Renameat(dirFD, tmpName, dirFD, name); err != nil {
		cleanup()
		return err
	}
	_ = parent.Sync()
	return nil
}

func unlinkChildNoFollow(parent *os.File, name string, confirm func(FileMeta) error) error {
	if confirm != nil {
		meta, err := statChildNoFollow(parent, name)
		if err != nil {
			return err
		}
		if err := confirm(meta); err != nil {
			return err
		}
	}
	err := syscall.Unlinkat(int(parent.Fd()), name)
	if errors.Is(err, syscall.ENOENT) {
		return os.ErrNotExist
	}
	return err
}

func mkdirChildNoFollow(parent *os.File, name string, perm os.FileMode) error {
	err := syscall.Mkdirat(int(parent.Fd()), name, uint32(perm&0o777))
	if errors.Is(err, syscall.EEXIST) {
		return os.ErrExist
	}
	return err
}

func removeDirChildNoFollow(parent *os.File, name string, expected *FileMeta) error {
	if expected != nil {
		current, err := statChildNoFollow(parent, name)
		if err != nil {
			return err
		}
		if !current.SameObject(*expected) {
			return ErrUnknownIdentity
		}
	}
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	_, _, errno := syscall.Syscall(syscall.SYS_UNLINKAT, parent.Fd(), uintptr(unsafe.Pointer(p)), uintptr(linuxATRemoveDir))
	if errno == 0 {
		return nil
	}
	if errno == syscall.ENOENT {
		return os.ErrNotExist
	}
	return errno
}

func supportsDirFDLinks() bool {
	return true
}

func readlinkChild(parent *os.File, name string) (string, error) {
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return "", err
	}
	for size := 256; size <= 65536; size *= 2 {
		buf := make([]byte, size)
		n, _, errno := syscall.Syscall6(
			syscall.SYS_READLINKAT,
			parent.Fd(),
			uintptr(unsafe.Pointer(p)),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(len(buf)),
			0,
			0,
		)
		if errno != 0 {
			if errno == syscall.ENOENT {
				return "", os.ErrNotExist
			}
			return "", errno
		}
		if int(n) < len(buf) {
			return string(buf[:n]), nil
		}
	}
	return "", ErrOutsideRoot
}
