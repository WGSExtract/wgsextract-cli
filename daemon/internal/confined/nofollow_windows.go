//go:build windows

package confined

import (
	"encoding/binary"
	"errors"
	"math/big"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

const (
	ntObjCaseInsensitive            = 0x00000040
	ntObjDontReparse                = 0x00001000
	ntSynchronize                   = 0x00100000
	ntDelete                        = 0x00010000
	ntFileListDirectory             = 0x00000001
	ntFileReadData                  = 0x00000001
	ntFileTraverse                  = 0x00000020
	ntFileReadAttributes            = 0x00000080
	ntFileShareRead                 = 0x00000001
	ntFileShareWrite                = 0x00000002
	ntFileShareDelete               = 0x00000004
	ntFileDirectoryFile             = 0x00000001
	ntFileSynchronousIO             = 0x00000020
	ntFileNonDirectoryFile          = 0x00000040
	ntFileOpenReparsePoint          = 0x00200000
	winFileTypeDisk                 = 0x0001
	winFileBasicInfoClass           = 0
	winFileDispositionClass         = 4
	winFileAttributeTagInfoClass    = 9
	winFileIdInfoClass              = 18
	winDriveRemovable               = 2
	winDriveFixed                   = 3
	winDriveCDROM                   = 5
	winDriveRAMDisk                 = 6
	winErrSharingViolation          = syscall.Errno(32)
	winErrReparsePoint              = syscall.Errno(4390)
	winErrCantAccessFile            = syscall.Errno(1920)
	ntStatusReparsePointEncountered = uint32(0xC000050B)
	ntStatusStoppedOnSymlink        = uint32(0x8000002D)
	ntStatusStoppedOnSymlinkAlt     = uint32(0x80000603)
	ntStatusNotAReparsePoint        = uint32(0xC0000275)
	ntStatusFileIsADirectory        = uint32(0xC00000BA)
	ntStatusNotADirectory           = uint32(0xC0000103)
	filetimeEpochDiff100ns          = 116444736000000000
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

type fileIdInfo struct {
	VolumeSerialNumber uint64
	FileId             [16]byte
}

type fileAttributeTagInfo struct {
	FileAttributes uint32
	ReparseTag     uint32
}

func queryFileAttributeTagInfo(h syscall.Handle) (fileAttributeTagInfo, error) {
	var info fileAttributeTagInfo
	r1, _, callErr := procGetFileInformationByHandleE.Call(
		uintptr(h),
		uintptr(winFileAttributeTagInfoClass),
		uintptr(unsafe.Pointer(&info)),
		uintptr(unsafe.Sizeof(info)),
	)
	if r1 == 0 {
		if callErr != nil && callErr != syscall.Errno(0) {
			return fileAttributeTagInfo{}, callErr
		}
		return fileAttributeTagInfo{}, ErrSymlink
	}
	return info, nil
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

func ntStatusToError(status int32) error {
	code := uint32(status)
	if code == ntStatusReparsePointEncountered ||
		code == ntStatusStoppedOnSymlink ||
		code == ntStatusStoppedOnSymlinkAlt ||
		code == ntStatusNotAReparsePoint {
		return ErrSymlink
	}
	if code == ntStatusFileIsADirectory {
		return ErrNotRegular
	}
	if code == ntStatusNotADirectory {
		return syscall.ENOTDIR
	}
	dosR1, _, _ := procRtlNtStatusToDosError.Call(uintptr(code))
	errno := syscall.Errno(dosR1)
	switch {
	case errors.Is(errno, winErrSharingViolation):
		return ErrFileBusy
	case errors.Is(errno, syscall.ERROR_FILE_NOT_FOUND), errors.Is(errno, syscall.ERROR_PATH_NOT_FOUND):
		return os.ErrNotExist
	case errors.Is(errno, winErrReparsePoint):
		return ErrSymlink
	case errors.Is(errno, winErrCantAccessFile):
		return errno
	default:
		return errno
	}
}

func ntOpenHandleRaw(parent syscall.Handle, name string, access, sharing, options uint32, dontReparse bool) (syscall.Handle, int32, error) {
	utf16, err := syscall.UTF16FromString(name)
	if err != nil {
		return 0, 0, err
	}
	// Exclude trailing NUL from UNICODE_STRING.Length.
	byteLen := (len(utf16) - 1) * 2
	if byteLen > 65534 {
		return 0, 0, ErrOutsideRoot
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
		return 0, status, ntStatusToError(status)
	}
	return h, status, nil
}

func ntOpenHandle(parent syscall.Handle, name string, access, sharing, options uint32, dontReparse bool) (syscall.Handle, error) {
	h, _, err := ntOpenHandleRaw(parent, name, access, sharing, options, dontReparse)
	return h, err
}

// ntOpenRelativeNoFollow mirrors src/wgsextract_cli/core/windows_no_reparse.py:
// open a single component relative to an already-open parent with OBJ_DONT_REPARSE.
// If NtOpenFile stops at a reparse point (STATUS_REPARSE_POINT_ENCOUNTERED), retry
// that single component with FILE_OPEN_REPARSE_POINT and inspect FileAttributeTagInfo
// on the exact returned handle without reopening by name. Hydrated Cloud Filter
// reparse points (IO_REPARSE_TAG_CLOUD*) are accepted; links, junctions, unknown or
// non-cloud reparse tags are refused with ErrSymlink, and online-only cloud files are
// refused with ErrOnlineOnly before any data read can trigger recall.
func ntOpenRelativeNoFollow(parent syscall.Handle, name string, access, sharing, options uint32, isDir bool) (syscall.Handle, error) {
	h, status, err := ntOpenHandleRaw(parent, name, access, sharing, options, true)
	if err == nil {
		return h, nil
	}
	if parent == 0 || uint32(status) != ntStatusReparsePointEncountered {
		return 0, err
	}
	h, _, retryErr := ntOpenHandleRaw(
		parent,
		name,
		access|ntFileReadAttributes,
		sharing,
		options|ntFileOpenReparsePoint,
		false,
	)
	if retryErr != nil {
		return 0, retryErr
	}
	tagInfo, qerr := queryFileAttributeTagInfo(h)
	if qerr != nil {
		_ = syscall.CloseHandle(h)
		return 0, qerr
	}
	if isWindowsDisallowedReparse(tagInfo.FileAttributes, tagInfo.ReparseTag) {
		_ = syscall.CloseHandle(h)
		return 0, ErrSymlink
	}
	if !isDir {
		if (tagInfo.FileAttributes & winAttrDirectory) != 0 {
			_ = syscall.CloseHandle(h)
			return 0, ErrNotRegular
		}
		if (tagInfo.FileAttributes & winCloudOfflineMask) != 0 {
			_ = syscall.CloseHandle(h)
			return 0, ErrOnlineOnly
		}
	}
	return h, nil
}

func openDirNoFollow(absDir string) (*os.File, error) {
	anchor, segments, err := parseWindowsLocalDirPath(filepath.Clean(absDir))
	if err != nil {
		return nil, err
	}
	if !isLocalDriveAnchor(anchor) {
		return nil, ErrOutsideRoot
	}
	h, err := ntOpenHandle(
		0,
		`\??\`+anchor,
		winNtDirReadAccess,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileSynchronousIO,
		true,
	)
	if err != nil {
		return nil, err
	}
	cur := os.NewFile(uintptr(h), anchor)
	for _, seg := range segments {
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
	h, err := ntOpenRelativeNoFollow(
		syscall.Handle(parent.Fd()),
		name,
		winNtDirReadAccess,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileSynchronousIO,
		true,
	)
	runtime.KeepAlive(parent)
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
	h, err := ntOpenRelativeNoFollow(
		syscall.Handle(parent.Fd()),
		name,
		ntSynchronize|ntFileReadData|ntFileReadAttributes,
		sharing,
		ntFileNonDirectoryFile|ntFileSynchronousIO,
		false,
	)
	runtime.KeepAlive(parent)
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
	runtime.KeepAlive(parent)
	if err != nil {
		return FileMeta{}, err
	}
	defer syscall.CloseHandle(h)
	return metaFromHandle(h)
}

func fileHandleMeta(f *os.File) (FileMeta, error) {
	meta, err := metaFromHandle(syscall.Handle(f.Fd()))
	runtime.KeepAlive(f)
	return meta, err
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
	if (attrs & winAttrReparsePoint) != 0 {
		if tagInfo, qerr := queryFileAttributeTagInfo(h); qerr == nil {
			attrs = tagInfo.FileAttributes
			reparseTag = tagInfo.ReparseTag
		}
		// If FileAttributeTagInfo fails, reparseTag remains 0 so
		// classifyWindowsFileMeta fails closed as a disallowed reparse point.
	}

	dev := uint64(byHandle.VolumeSerialNumber)
	ino := (uint64(byHandle.FileIndexHigh) << 32) | uint64(byHandle.FileIndexLow)
	var idInfo fileIdInfo
	var ino128 string
	ino128Unavailable := true
	r2, _, _ := procGetFileInformationByHandleE.Call(
		uintptr(h),
		uintptr(winFileIdInfoClass),
		uintptr(unsafe.Pointer(&idInfo)),
		uintptr(unsafe.Sizeof(idInfo)),
	)
	if r2 != 0 && idInfo.VolumeSerialNumber != 0 {
		// FILE_ID_128 is a little-endian unsigned integer, unlike the legacy file index.
		fullID := new(big.Int).SetUint64(binary.LittleEndian.Uint64(idInfo.FileId[8:]))
		fullID.Lsh(fullID, 64)
		fullID.Or(fullID, new(big.Int).SetUint64(binary.LittleEndian.Uint64(idInfo.FileId[:8])))
		ino128 = fullID.String()
		ino128Unavailable = false
		// Match CPython 3.12+ os.stat(path).st_dev (64-bit NTFS VolumeSerialNumber from FileIdInfo).
		dev = idInfo.VolumeSerialNumber
		if idInfo.FileId[8]|idInfo.FileId[9]|idInfo.FileId[10]|idInfo.FileId[11]|idInfo.FileId[12]|idInfo.FileId[13]|idInfo.FileId[14]|idInfo.FileId[15] == 0 {
			if idLo := binary.LittleEndian.Uint64(idInfo.FileId[:8]); idLo != 0 {
				ino = idLo
			}
		}
	}

	isReg, isDir, isSymlink, isOnlineOnly := classifyWindowsFileMeta(isDisk, attrs, reparseTag)
	return FileMeta{
		Dev:               dev,
		Ino:               ino,
		Ino128:            ino128,
		Ino128Unavailable: ino128Unavailable,
		Nlink:             uint64(byHandle.NumberOfLinks),
		Size:              (int64(byHandle.FileSizeHigh) << 32) | int64(byHandle.FileSizeLow),
		MtimeNs:           mtimeNs,
		CtimeNs:           ctimeNs,
		BirthTimeNs:       birthNs,
		IsRegular:         isReg,
		IsDir:             isDir,
		IsSymlink:         isSymlink,
		IsOnlineOnly:      isOnlineOnly,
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
	runtime.KeepAlive(parent)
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
	runtime.KeepAlive(parent)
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

func supportsDirFDLinks() bool {
	return false
}

func readlinkChild(_ *os.File, _ string) (string, error) {
	return "", ErrSymlink
}
