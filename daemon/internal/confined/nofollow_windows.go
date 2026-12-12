//go:build windows

package confined

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

const (
	ntObjCaseInsensitive       = 0x00000040
	ntObjDontReparse           = 0x00001000
	ntSynchronize              = 0x00100000
	ntDelete                   = 0x00010000
	ntFileListDirectory        = 0x00000001
	ntFileReadData             = 0x00000001
	ntFileTraverse             = 0x00000020
	ntFileReadAttributes       = 0x00000080
	ntFileShareRead            = 0x00000001
	ntFileShareWrite           = 0x00000002
	ntFileShareDelete          = 0x00000004
	ntFileDirectoryFile        = 0x00000001
	ntFileSynchronousIO        = 0x00000020
	ntFileNonDirectoryFile     = 0x00000040
	ntFileOpenReparsePoint     = 0x00200000
	ntStatusStoppedOnSymlink   = 0x8000002D
	ntStatusNotAReparsePoint   = 0xC0000275
	ntStatusReparseEncountered = 0xC000050B
	ntStatusFileIsADirectory   = 0xC00000BA
	ntStatusNotADirectory      = 0xC0000103
	winFileTypeDisk            = 0x0001
	winFileBasicInfoClass      = 0
	winFileDispositionClass    = 4
	winFileAttributeTagClass   = 9
	winDriveRemovable          = 2
	winDriveFixed              = 3
	winDriveCDROM              = 5
	winDriveRAMDisk            = 6
	winErrSharingViolation     = syscall.Errno(32)
	winErrReparsePoint         = syscall.Errno(4390)
	winErrCantAccessFile       = syscall.Errno(1920)
	filetimeEpochDiff100ns     = 116444736000000000
)

var (
	ntdll                           = syscall.NewLazyDLL("ntdll.dll")
	procNtOpenFile                  = ntdll.NewProc("NtOpenFile")
	procRtlNtStatusToDosError       = ntdll.NewProc("RtlNtStatusToDosError")
	kernel32                        = syscall.NewLazyDLL("kernel32.dll")
	procGetDriveTypeW               = kernel32.NewProc("GetDriveTypeW")
	procGetFileType                 = kernel32.NewProc("GetFileType")
	procGetFileInformationByHandleE = kernel32.NewProc("GetFileInformationByHandleEx")
	procSetFileInformationByHandle  = kernel32.NewProc("SetFileInformationByHandle")
)

type unicodeString struct {
	Length        uint16
	MaximumLength uint16
	Buffer        *uint16
}

type objectAttributes struct {
	Length                   uint32
	RootDirectory            syscall.Handle
	ObjectName               *unicodeString
	Attributes               uint32
	SecurityDescriptor       uintptr
	SecurityQualityOfService uintptr
}

type ioStatusBlock struct {
	Status      uintptr
	Information uintptr
}

type fileBasicInfo struct {
	CreationTime   int64
	LastAccessTime int64
	LastWriteTime  int64
	ChangeTime     int64
	FileAttributes uint32
	_              uint32
}

type fileAttributeTagInfo struct {
	FileAttributes uint32
	ReparseTag     uint32
}

func queryAttributeTagInfo(h syscall.Handle) (fileAttributeTagInfo, bool) {
	var info fileAttributeTagInfo
	r1, _, _ := procGetFileInformationByHandleE.Call(
		uintptr(h),
		uintptr(winFileAttributeTagClass),
		uintptr(unsafe.Pointer(&info)),
		uintptr(unsafe.Sizeof(info)),
	)
	return info, r1 != 0
}

func isLocalDriveAnchor(anchor string) bool {
	ptr, err := syscall.UTF16PtrFromString(anchor)
	if err != nil {
		return false
	}
	r1, _, _ := procGetDriveTypeW.Call(uintptr(unsafe.Pointer(ptr)))
	switch uint32(r1) {
	case winDriveRemovable, winDriveFixed, winDriveCDROM, winDriveRAMDisk:
		return true
	default:
		return false
	}
}

func ntOpenHandle(parent syscall.Handle, name string, access, sharing, options uint32, dontReparse bool) (syscall.Handle, error) {
	utf16, err := syscall.UTF16FromString(name)
	if err != nil {
		return 0, err
	}
	// Exclude trailing NUL from UNICODE_STRING.Length.
	byteLen := (len(utf16) - 1) * 2
	if byteLen > 65534 {
		return 0, ErrOutsideRoot
	}
	us := unicodeString{
		Length:        uint16(byteLen),
		MaximumLength: uint16(len(utf16) * 2),
		Buffer:        &utf16[0],
	}
	attrs := uint32(ntObjCaseInsensitive)
	if dontReparse {
		attrs |= ntObjDontReparse
	}
	oa := objectAttributes{
		Length:        uint32(unsafe.Sizeof(objectAttributes{})),
		RootDirectory: parent,
		ObjectName:    &us,
		Attributes:    attrs,
	}
	var iosb ioStatusBlock
	var h syscall.Handle
	r1, _, _ := procNtOpenFile.Call(
		uintptr(unsafe.Pointer(&h)),
		uintptr(access),
		uintptr(unsafe.Pointer(&oa)),
		uintptr(unsafe.Pointer(&iosb)),
		uintptr(sharing),
		uintptr(options),
	)
	runtime.KeepAlive(utf16)
	runtime.KeepAlive(&us)
	runtime.KeepAlive(&oa)

	status := int32(r1)
	if status < 0 {
		code := uint32(status)
		if code == ntStatusStoppedOnSymlink || code == ntStatusNotAReparsePoint || code == ntStatusReparseEncountered {
			return 0, ErrSymlink
		}
		if code == ntStatusFileIsADirectory {
			return 0, ErrNotRegular
		}
		if code == ntStatusNotADirectory {
			return 0, syscall.ENOTDIR
		}
		dosR1, _, _ := procRtlNtStatusToDosError.Call(uintptr(code))
		errno := syscall.Errno(dosR1)
		switch {
		case errors.Is(errno, winErrSharingViolation):
			return 0, ErrFileBusy
		case errors.Is(errno, syscall.ERROR_FILE_NOT_FOUND), errors.Is(errno, syscall.ERROR_PATH_NOT_FOUND):
			return 0, os.ErrNotExist
		case errors.Is(errno, winErrReparsePoint):
			return 0, ErrSymlink
		case errors.Is(errno, winErrCantAccessFile):
			return 0, errno
		default:
			return 0, errno
		}
	}
	return h, nil
}

// ntOpenChildNoFollow opens a single child entry relative to an already-open parent directory
// handle without following symlinks, junctions, mount points, or unknown reparse points.
// For a verified non-surrogate cloud reparse point (e.g. OneDrive Files On-Demand), it reopens
// that single child with FILE_OPEN_REPARSE_POINT and validates FileAttributeTagInfo on the
// exact opened handle before returning it.
func ntOpenChildNoFollow(parent syscall.Handle, name string, access, sharing, options uint32, isFile bool) (syscall.Handle, error) {
	h, err := ntOpenHandle(parent, name, access, sharing, options, true)
	if err == nil {
		return h, nil
	}
	if !errors.Is(err, ErrSymlink) {
		return 0, err
	}
	// Retry single child with FILE_OPEN_REPARSE_POINT so verified non-surrogate cloud reparse
	// points (such as hydrated OneDrive files/folders) remain accessible without ever following
	// a symlink, junction, mount point, or unknown reparse tag.
	h, rerr := ntOpenHandle(
		parent,
		name,
		access|ntFileReadAttributes,
		sharing,
		options|ntFileOpenReparsePoint,
		false,
	)
	if rerr != nil {
		return 0, rerr
	}
	tagInfo, ok := queryAttributeTagInfo(h)
	if !ok {
		_ = syscall.CloseHandle(h)
		return 0, ErrSymlink
	}
	if (tagInfo.FileAttributes & WindowsAttrReparsePoint) != 0 {
		if IsWindowsReparseLinkTag(tagInfo.ReparseTag) {
			_ = syscall.CloseHandle(h)
			return 0, ErrSymlink
		}
	}
	if isFile && (tagInfo.FileAttributes&WindowsCloudOfflineMask) != 0 {
		_ = syscall.CloseHandle(h)
		return 0, ErrOnlineOnly
	}
	return h, nil
}

func openDirNoFollow(absDir string) (*os.File, error) {
	cleaned := filepath.Clean(absDir)
	if len(cleaned) < 3 || cleaned[1] != ':' || (cleaned[2] != '\\' && cleaned[2] != '/') {
		return nil, ErrOutsideRoot
	}
	if strings.ContainsRune(cleaned, 0) {
		return nil, ErrOutsideRoot
	}
	anchor := cleaned[:2] + `\`
	if !isLocalDriveAnchor(anchor) {
		return nil, ErrOutsideRoot
	}
	h, err := ntOpenHandle(
		0,
		`\??\`+anchor,
		ntSynchronize|ntFileListDirectory|ntFileTraverse,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileSynchronousIO,
		true,
	)
	if err != nil {
		return nil, err
	}
	cur := os.NewFile(uintptr(h), anchor)
	rest := strings.TrimPrefix(cleaned[3:], `\`)
	if rest == "" {
		return cur, nil
	}
	for _, seg := range strings.Split(rest, `\`) {
		if seg == "" || seg == "." || seg == ".." || strings.ContainsRune(seg, ':') {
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
	if strings.ContainsRune(name, ':') {
		return nil, ErrOutsideRoot
	}
	h, err := ntOpenChildNoFollow(
		syscall.Handle(parent.Fd()),
		name,
		ntSynchronize|ntFileListDirectory|ntFileTraverse,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileSynchronousIO,
		false,
	)
	if err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(h), filepath.Join(parent.Name(), name)), nil
}

func openChildFileNoFollow(parent *os.File, name string, strictShare bool) (*os.File, error) {
	if strings.ContainsRune(name, ':') {
		return nil, ErrOutsideRoot
	}
	sharing := uint32(ntFileShareRead)
	if !strictShare {
		sharing = ntFileShareRead | ntFileShareWrite | ntFileShareDelete
	}
	h, err := ntOpenChildNoFollow(
		syscall.Handle(parent.Fd()),
		name,
		ntSynchronize|ntFileReadData|ntFileReadAttributes,
		sharing,
		ntFileNonDirectoryFile|ntFileSynchronousIO,
		true,
	)
	if err != nil {
		return nil, err
	}
	ft, _, _ := procGetFileType.Call(uintptr(h))
	if uint32(ft) != winFileTypeDisk {
		_ = syscall.CloseHandle(h)
		return nil, ErrNotRegular
	}
	return os.NewFile(uintptr(h), filepath.Join(parent.Name(), name)), nil
}

func statChildNoFollow(parent *os.File, name string) (FileMeta, error) {
	if strings.ContainsRune(name, ':') {
		return FileMeta{}, ErrOutsideRoot
	}
	// Open metadata-only (FILE_READ_ATTRIBUTES, no FILE_READ_DATA) with FILE_OPEN_REPARSE_POINT
	// so cloud placeholders are never hydrated and symlinks/junctions are inspected without following.
	h, err := ntOpenHandle(
		syscall.Handle(parent.Fd()),
		name,
		ntSynchronize|ntFileReadAttributes,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileOpenReparsePoint|ntFileSynchronousIO,
		false,
	)
	if err != nil {
		return FileMeta{}, err
	}
	defer syscall.CloseHandle(h)
	return metaFromHandle(h)
}

func fileHandleMeta(f *os.File) (FileMeta, error) {
	return metaFromHandle(syscall.Handle(f.Fd()))
}

func filetimeToUnixNano(ft int64) int64 {
	return (ft - filetimeEpochDiff100ns) * 100
}

func metaFromHandle(h syscall.Handle) (FileMeta, error) {
	var byHandle syscall.ByHandleFileInformation
	if err := syscall.GetFileInformationByHandle(h, &byHandle); err != nil {
		return FileMeta{}, err
	}
	ft, _, _ := procGetFileType.Call(uintptr(h))
	isDisk := uint32(ft) == winFileTypeDisk

	mtimeNs := byHandle.LastWriteTime.Nanoseconds()
	birthNs := byHandle.CreationTime.Nanoseconds()
	ctimeNs := mtimeNs
	attrs := byHandle.FileAttributes

	var basic fileBasicInfo
	r1, _, _ := procGetFileInformationByHandleE.Call(
		uintptr(h),
		uintptr(winFileBasicInfoClass),
		uintptr(unsafe.Pointer(&basic)),
		uintptr(unsafe.Sizeof(basic)),
	)
	if r1 != 0 {
		mtimeNs = filetimeToUnixNano(basic.LastWriteTime)
		ctimeNs = filetimeToUnixNano(basic.ChangeTime)
		birthNs = filetimeToUnixNano(basic.CreationTime)
		attrs = basic.FileAttributes
	}

	var reparseTag uint32
	if (attrs & WindowsAttrReparsePoint) != 0 {
		if tagInfo, ok := queryAttributeTagInfo(h); ok {
			attrs = tagInfo.FileAttributes
			reparseTag = tagInfo.ReparseTag
		}
		// If FileAttributeTagInfo fails, reparseTag stays 0 and ClassifyWindowsFileMeta fails closed as IsSymlink=true.
	}

	isReg, isDir, isSymlink, isOnlineOnly := ClassifyWindowsFileMeta(attrs, reparseTag, isDisk)
	return FileMeta{
		Dev:          uint64(byHandle.VolumeSerialNumber),
		Ino:          (uint64(byHandle.FileIndexHigh) << 32) | uint64(byHandle.FileIndexLow),
		Nlink:        uint64(byHandle.NumberOfLinks),
		Size:         (int64(byHandle.FileSizeHigh) << 32) | int64(byHandle.FileSizeLow),
		MtimeNs:      mtimeNs,
		CtimeNs:      ctimeNs,
		BirthTimeNs:  birthNs,
		IsRegular:    isReg,
		IsDir:        isDir,
		IsSymlink:    isSymlink,
		IsOnlineOnly: isOnlineOnly,
	}, nil
}

func openVerifiedWindowsRoot(parent *os.File) (*os.Root, error) {
	parentMeta, err := fileHandleMeta(parent)
	if err != nil {
		return nil, err
	}
	root, err := os.OpenRoot(parent.Name())
	if err != nil {
		return nil, err
	}
	// Verify the opened os.Root matches the pinned no-reparse directory handle.
	dot, err := root.Open(".")
	if err != nil {
		_ = root.Close()
		return nil, err
	}
	dotMeta, merr := fileHandleMeta(dot)
	_ = dot.Close()
	if merr != nil || dotMeta.Dev != parentMeta.Dev || dotMeta.Ino != parentMeta.Ino {
		_ = root.Close()
		return nil, ErrSymlink
	}
	return root, nil
}

func writeFileAtomicInDir(parent *os.File, name string, data []byte, createPerm os.FileMode, _ *os.FileMode) error {
	if strings.ContainsRune(name, ':') {
		return ErrOutsideRoot
	}
	root, err := openVerifiedWindowsRoot(parent)
	if err != nil {
		return err
	}
	defer root.Close()

	var tmpName string
	var tmpFile *os.File
	for attempt := 0; attempt < 8; attempt++ {
		tmpName, err = randomTempChildName()
		if err != nil {
			return err
		}
		tmpFile, err = root.OpenFile(tmpName, os.O_WRONLY|os.O_CREATE|os.O_EXCL, createPerm&0o777)
		if err == nil {
			break
		}
		if !errors.Is(err, os.ErrExist) {
			return err
		}
	}
	if err != nil {
		return err
	}
	cleanup := func() {
		_ = root.Remove(tmpName)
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
	if err := root.Rename(tmpName, name); err != nil {
		cleanup()
		return err
	}
	return nil
}

func createChildFileExclusiveNoFollow(parent *os.File, name string, perm os.FileMode) (*os.File, error) {
	if strings.ContainsRune(name, ':') {
		return nil, ErrOutsideRoot
	}
	root, err := openVerifiedWindowsRoot(parent)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	return root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, perm&0o777)
}

func setDeleteDisposition(h syscall.Handle) error {
	disp := uint8(1)
	r1, _, callErr := procSetFileInformationByHandle.Call(
		uintptr(h),
		uintptr(winFileDispositionClass),
		uintptr(unsafe.Pointer(&disp)),
		uintptr(unsafe.Sizeof(disp)),
	)
	if r1 == 0 {
		if callErr != nil && callErr != syscall.Errno(0) {
			return callErr
		}
		return syscall.EIO
	}
	return nil
}

func unlinkChildNoFollow(parent *os.File, name string) error {
	if strings.ContainsRune(name, ':') {
		return ErrOutsideRoot
	}
	// FILE_NON_DIRECTORY_FILE enforces the file-only contract in the kernel,
	// while FILE_OPEN_REPARSE_POINT ensures symlinks are never followed.
	h, err := ntOpenHandle(
		syscall.Handle(parent.Fd()),
		name,
		ntDelete|ntFileReadAttributes|ntSynchronize,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileNonDirectoryFile|ntFileOpenReparsePoint|ntFileSynchronousIO,
		false,
	)
	if err != nil {
		return err
	}
	defer syscall.CloseHandle(h)
	meta, merr := metaFromHandle(h)
	if merr != nil {
		return merr
	}
	if meta.IsDir {
		return ErrNotRegular
	}
	return setDeleteDisposition(h)
}

func mkdirChildNoFollow(parent *os.File, name string, perm os.FileMode) error {
	if strings.ContainsRune(name, ':') {
		return ErrOutsideRoot
	}
	root, err := openVerifiedWindowsRoot(parent)
	if err != nil {
		return err
	}
	defer root.Close()
	return root.Mkdir(name, perm&0o777)
}

func removeDirChildNoFollow(parent *os.File, name string) error {
	if strings.ContainsRune(name, ':') {
		return ErrOutsideRoot
	}
	// FILE_DIRECTORY_FILE enforces the empty-directory-only contract in the kernel,
	// while FILE_OPEN_REPARSE_POINT ensures junctions/directory symlinks are never followed.
	h, err := ntOpenHandle(
		syscall.Handle(parent.Fd()),
		name,
		ntDelete|ntFileReadAttributes|ntSynchronize,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileOpenReparsePoint|ntFileSynchronousIO,
		false,
	)
	if err != nil {
		return err
	}
	defer syscall.CloseHandle(h)
	meta, merr := metaFromHandle(h)
	if merr != nil {
		return merr
	}
	if meta.IsSymlink {
		return ErrSymlink
	}
	if !meta.IsDir {
		return ErrNotRegular
	}
	return setDeleteDisposition(h)
}
