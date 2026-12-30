//go:build darwin

package confined

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"unsafe"

	"github.com/ebitengine/purego"
)

const (
	darwinSFDataless        uint32 = 0x40000000
	darwinATSymLinkNoFollow int32  = 0x20
	darwinATRemoveDir       int32  = 0x80
)

var (
	darwinLibOnce       sync.Once
	darwinLibErr        error
	darwinSymOpenat     uintptr
	darwinSymFstatat    uintptr
	darwinSymReadlinkat uintptr
	darwinSymRename     uintptr
	darwinSymUnlink     uintptr
	darwinSymMkdir      uintptr
)

func initDarwinOpenat() error {
	darwinLibOnce.Do(func() {
		handle, err := purego.Dlopen("/usr/lib/libSystem.B.dylib", purego.RTLD_NOW|purego.RTLD_GLOBAL)
		if err != nil {
			darwinLibErr = fmt.Errorf("dlopen libSystem.B.dylib: %w", err)
			return
		}
		fstatatSym := "fstatat"
		if runtime.GOARCH == "amd64" {
			fstatatSym = "fstatat64"
		}
		syms := []struct {
			name string
			dst  *uintptr
		}{
			{"openat", &darwinSymOpenat},
			{fstatatSym, &darwinSymFstatat},
			{"readlinkat", &darwinSymReadlinkat},
			{"renameat", &darwinSymRename},
			{"unlinkat", &darwinSymUnlink},
			{"mkdirat", &darwinSymMkdir},
		}
		for _, item := range syms {
			sym, serr := purego.Dlsym(handle, item.name)
			if serr != nil {
				darwinLibErr = fmt.Errorf("dlsym %s: %w", item.name, serr)
				return
			}
			*item.dst = sym
		}
	})
	return darwinLibErr
}

// darwinSyscallErrno decodes the 32-bit errno captured on the calling OS thread inside
// purego's syscallX assembly trampoline (sys_arm64.s / sys_amd64.s call __error() before
// returning to Go, loading 64 bits from int *errno, so the low 32 bits are the exact errno).
func darwinSyscallErrno(raw uintptr) error {
	e := int32(uint32(raw))
	if e <= 0 {
		return syscall.EIO
	}
	return syscall.Errno(e)
}

func openatDarwinMode(dirfd int, name string, flags int, mode uint32) (int, error) {
	if err := initDarwinOpenat(); err != nil {
		return -1, err
	}
	cpath, err := syscall.BytePtrFromString(name)
	if err != nil {
		return -1, err
	}
	for {
		var r1, rawErr uintptr
		if runtime.GOARCH == "arm64" {
			// Darwin arm64 ABI passes variadic arguments (mode_t in openat) on the stack at 0(RSP),
			// NOT in X3. purego.SyscallN places argument 9 (a9) at 0(RSP) in sys_arm64.s.
			r1, _, rawErr = purego.SyscallN(
				darwinSymOpenat,
				uintptr(int32(dirfd)),
				uintptr(unsafe.Pointer(cpath)),
				uintptr(int32(flags)),
				0, 0, 0, 0, 0,
				uintptr(mode),
			)
		} else {
			// System V amd64 ABI passes the 4th integer argument (mode_t) in RCX (a4) with AL=0.
			r1, _, rawErr = purego.SyscallN(
				darwinSymOpenat,
				uintptr(int32(dirfd)),
				uintptr(unsafe.Pointer(cpath)),
				uintptr(int32(flags)),
				uintptr(mode),
			)
		}
		runtime.KeepAlive(cpath)
		fd := int32(r1)
		if fd >= 0 {
			return int(fd), nil
		}
		callErr := darwinSyscallErrno(rawErr)
		if errors.Is(callErr, syscall.EINTR) {
			continue
		}
		return -1, callErr
	}
}

func openatDarwin(dirfd int, name string, flags int) (int, error) {
	return openatDarwinMode(dirfd, name, flags, 0)
}

func renameatDarwin(olddirfd int, oldname string, newdirfd int, newname string) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	oldP, err := syscall.BytePtrFromString(oldname)
	if err != nil {
		return err
	}
	newP, err := syscall.BytePtrFromString(newname)
	if err != nil {
		return err
	}
	for {
		r1, _, rawErr := purego.SyscallN(
			darwinSymRename,
			uintptr(int32(olddirfd)),
			uintptr(unsafe.Pointer(oldP)),
			uintptr(int32(newdirfd)),
			uintptr(unsafe.Pointer(newP)),
		)
		runtime.KeepAlive(oldP)
		runtime.KeepAlive(newP)
		if int32(r1) == 0 {
			return nil
		}
		callErr := darwinSyscallErrno(rawErr)
		if errors.Is(callErr, syscall.EINTR) {
			continue
		}
		return callErr
	}
}

func unlinkatDarwin(dirfd int, name string, flags int32) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	cpath, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	for {
		r1, _, rawErr := purego.SyscallN(
			darwinSymUnlink,
			uintptr(int32(dirfd)),
			uintptr(unsafe.Pointer(cpath)),
			uintptr(flags),
		)
		runtime.KeepAlive(cpath)
		if int32(r1) == 0 {
			return nil
		}
		callErr := darwinSyscallErrno(rawErr)
		if errors.Is(callErr, syscall.EINTR) {
			continue
		}
		return callErr
	}
}

func mkdiratDarwin(dirfd int, name string, mode uint32) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	cpath, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	for {
		r1, _, rawErr := purego.SyscallN(
			darwinSymMkdir,
			uintptr(int32(dirfd)),
			uintptr(unsafe.Pointer(cpath)),
			uintptr(mode),
		)
		runtime.KeepAlive(cpath)
		if int32(r1) == 0 {
			return nil
		}
		callErr := darwinSyscallErrno(rawErr)
		if errors.Is(callErr, syscall.EINTR) {
			continue
		}
		return callErr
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

func fstatatDarwin(dirfd int, name string, st *syscall.Stat_t, flags int32) error {
	if err := initDarwinOpenat(); err != nil {
		return err
	}
	cpath, err := syscall.BytePtrFromString(name)
	if err != nil {
		return err
	}
	for {
		r1, _, rawErr := purego.SyscallN(
			darwinSymFstatat,
			uintptr(int32(dirfd)),
			uintptr(unsafe.Pointer(cpath)),
			uintptr(unsafe.Pointer(st)),
			uintptr(flags),
		)
		runtime.KeepAlive(cpath)
		runtime.KeepAlive(st)
		if int32(r1) == 0 {
			return nil
		}
		callErr := darwinSyscallErrno(rawErr)
		if errors.Is(callErr, syscall.EINTR) {
			continue
		}
		return callErr
	}
}

func statChildNoFollow(parent *os.File, name string) (FileMeta, error) {
	// fstatat(..., AT_SYMLINK_NOFOLLOW) inspects metadata directly without opening the vnode,
	// so it never follows symlinks, never materializes dataless cloud files, and never blocks on FIFOs.
	var st syscall.Stat_t
	if err := fstatatDarwin(int(parent.Fd()), name, &st, darwinATSymLinkNoFollow); err != nil {
		if errors.Is(err, syscall.ENOENT) {
			return FileMeta{}, os.ErrNotExist
		}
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
		Mode:         os.FileMode(st.Mode & 0o777),
		IsRegular:    isReg,
		IsDir:        kind == syscall.S_IFDIR,
		IsSymlink:    kind == syscall.S_IFLNK,
		IsOnlineOnly: isReg && (st.Flags&darwinSFDataless) != 0,
	}
}

func createChildFileExclusiveNoFollow(parent *os.File, name string, perm os.FileMode) (*os.File, error) {
	fd, err := openatDarwinMode(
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
		tmpFD, err = openatDarwinMode(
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
		_ = unlinkatDarwin(dirFD, tmpName, 0)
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
	err := unlinkatDarwin(int(parent.Fd()), name, darwinATRemoveDir)
	if errors.Is(err, syscall.ENOENT) {
		return os.ErrNotExist
	}
	return err
}

func supportsDirFDLinks() bool {
	return true
}

func readlinkChild(parent *os.File, name string) (string, error) {
	if err := initDarwinOpenat(); err != nil {
		return "", err
	}
	p, err := syscall.BytePtrFromString(name)
	if err != nil {
		return "", err
	}
	for size := 256; size <= 65536; size *= 2 {
		buf := make([]byte, size)
		r1, _, rawErrno := purego.SyscallN(
			darwinSymReadlinkat,
			parent.Fd(),
			uintptr(unsafe.Pointer(p)),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(len(buf)),
		)
		n := int(int64(r1))
		if n < 0 {
			e := darwinSyscallErrno(rawErrno)
			if errors.Is(e, syscall.ENOENT) {
				return "", os.ErrNotExist
			}
			return "", e
		}
		if n < len(buf) {
			return string(buf[:n]), nil
		}
	}
	return "", ErrOutsideRoot
}
