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
	ntObjCaseInsensitive   = 0x00000040
	ntObjDontReparse       = 0x00001000
	ntSynchronize          = 0x00100000
	ntFileListDirectory    = 0x00000001
	ntFileReadData         = 0x00000001
	ntFileTraverse         = 0x00000020
	ntFileReadAttributes   = 0x00000080
	ntFileShareRead        = 0x00000001
	ntFileShareWrite       = 0x00000002
	ntFileShareDelete      = 0x00000004
	ntFileDirectoryFile    = 0x00000001
	ntFileSynchronousIO    = 0x00000020
	ntFileNonDirectoryFile = 0x00000040
	ntFileOpenReparsePoint = 0x00200000
	winFileTypeDisk        = 0x0001
	winFileBasicInfoClass  = 0
	winDriveRemovable      = 2
	winDriveFixed          = 3
	winDriveCDROM          = 5
	winDriveRAMDisk        = 6
	winErrSharingViolation = syscall.Errno(32)
	winErrReparsePoint     = syscall.Errno(4390)
	winErrCantAccessFile   = syscall.Errno(1920)
	winAttrDirectory       = 0x10
	winAttrReparsePoint    = 0x400
	winAttrOffline         = 0x1000
	winAttrRecallOnOpen    = 0x40000
	winAttrRecallOnData    = 0x400000
	winCloudOfflineMask    = winAttrOffline | winAttrRecallOnOpen | winAttrRecallOnData
	filetimeEpochDiff100ns = 116444736000000000
)

var (
	ntdll                           = syscall.NewLazyDLL("ntdll.dll")
	procNtOpenFile                  = ntdll.NewProc("NtOpenFile")
	procRtlNtStatusToDosError       = ntdll.NewProc("RtlNtStatusToDosError")
	kernel32                        = syscall.NewLazyDLL("kernel32.dll")
	procGetDriveTypeW               = kernel32.NewProc("GetDriveTypeW")
	procGetFileType                 = kernel32.NewProc("GetFileType")
	procGetFileInformationByHandleE = kernel32.NewProc("GetFileInformationByHandleEx")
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
		dosR1, _, _ := procRtlNtStatusToDosError.Call(uintptr(uint32(status)))
		errno := syscall.Errno(dosR1)
		switch {
		case errors.Is(errno, winErrSharingViolation):
			return 0, ErrFileBusy
		case errors.Is(errno, syscall.ERROR_FILE_NOT_FOUND), errors.Is(errno, syscall.ERROR_PATH_NOT_FOUND):
			return 0, os.ErrNotExist
		case errors.Is(errno, winErrReparsePoint), errors.Is(errno, winErrCantAccessFile), errors.Is(errno, syscall.ERROR_ACCESS_DENIED):
			// STATUS_STOPPED_ON_SYMLINK / reparse refusal maps here.
			if status == -0x7FFFFFFF || uint32(status) == 0x8000002D || uint32(status) == 0xC0000275 {
				return 0, ErrSymlink
			}
			return 0, errno
		default:
			if uint32(status) == 0x8000002D || uint32(status) == 0xC0000275 {
				return 0, ErrSymlink
			}
			return 0, errno
		}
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
	h, err := ntOpenHandle(
		syscall.Handle(parent.Fd()),
		name,
		ntSynchronize|ntFileListDirectory|ntFileTraverse,
		ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
		ntFileDirectoryFile|ntFileSynchronousIO,
		true,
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
	h, err := ntOpenHandle(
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
		attrs = basic.FileAttributes
	}

	isReparse := (attrs & winAttrReparsePoint) != 0
	isDir := (attrs & winAttrDirectory) != 0
	isReg := isDisk && !isDir && !isReparse
	return FileMeta{
		Dev:          uint64(byHandle.VolumeSerialNumber),
		Ino:          (uint64(byHandle.FileIndexHigh) << 32) | uint64(byHandle.FileIndexLow),
		Nlink:        uint64(byHandle.NumberOfLinks),
		Size:         (int64(byHandle.FileSizeHigh) << 32) | int64(byHandle.FileSizeLow),
		MtimeNs:      mtimeNs,
		CtimeNs:      ctimeNs,
		IsRegular:    isReg,
		IsDir:        isDir && !isReparse,
		IsSymlink:    isReparse,
		IsOnlineOnly: isReg && (attrs&winCloudOfflineMask) != 0,
	}, nil
}
