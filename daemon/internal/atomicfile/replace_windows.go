package atomicfile

import (
	"errors"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	deleteAccess          = 0x00010000
	errorInvalidParameter = syscall.Errno(87)
	errorNotSupported     = syscall.Errno(50)
	fileRenameInfoEx      = 22
	renameReplaceIfExists = 0x1
	renamePOSIXSemantics  = 0x2
	renameAttempts        = 5
	renameRetryDelay      = 20 * time.Millisecond
	errorSharingViolation = syscall.Errno(32)
)

var (
	setFileInformationByHandle = syscall.NewLazyDLL("kernel32.dll").NewProc("SetFileInformationByHandle")
	fallbackWarning            sync.Once
)

type fileRenameInfo struct {
	Flags          uint32
	RootDirectory  syscall.Handle
	FileNameLength uint32
	FileName       [1]uint16
}

// Replace atomically renames a completed temporary file over its destination,
// allowing existing delete-sharing readers to finish reading the old file.
// The caller is responsible for syncing the file and its parent directory.
func Replace(source, target string) error {
	err := replaceWithFallback(source, target, renamePOSIX, os.Rename, time.Sleep)
	var linkErr *os.LinkError
	if err != nil && !errors.As(err, &linkErr) {
		return &os.LinkError{Op: "rename", Old: source, New: target, Err: err}
	}
	return err
}

func replaceWithFallback(source, target string, posix, legacy func(string, string) error, pause func(time.Duration)) error {
	err := posix(source, target)
	if !errors.Is(err, errorInvalidParameter) && !errors.Is(err, errorNotSupported) && !errors.Is(err, syscall.Errno(1)) {
		return err
	}
	fallbackWarning.Do(func() {
		log.Print("Atomic file replacement: Windows POSIX rename is unsupported; using rename with bounded sharing retries.")
	})
	for attempt := 0; attempt < renameAttempts; attempt++ {
		err = legacy(source, target)
		if !errors.Is(err, errorSharingViolation) && !errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return err
		}
		if attempt+1 < renameAttempts {
			pause(renameRetryDelay)
		}
	}
	return err
}

func absoluteWindowsPath(path string) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	if strings.HasPrefix(abs, `\\?\`) {
		return abs, nil
	}
	if strings.HasPrefix(abs, `\\`) {
		return `\\?\UNC\` + strings.TrimPrefix(abs, `\\`), nil
	}
	return `\\?\` + abs, nil
}

func renamePOSIX(source, target string) error {
	sourcePath, err := absoluteWindowsPath(source)
	if err != nil {
		return err
	}
	targetPath, err := absoluteWindowsPath(target)
	if err != nil {
		return err
	}
	sourceUTF16, err := syscall.UTF16PtrFromString(sourcePath)
	if err != nil {
		return err
	}
	name, err := syscall.UTF16FromString(targetPath)
	if err != nil {
		return err
	}
	handle, err := syscall.CreateFile(sourceUTF16, deleteAccess,
		syscall.FILE_SHARE_READ|syscall.FILE_SHARE_WRITE|syscall.FILE_SHARE_DELETE,
		nil, syscall.OPEN_EXISTING, syscall.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		return err
	}
	defer syscall.CloseHandle(handle)

	offset := unsafe.Offsetof(fileRenameInfo{}.FileName)
	buf := make([]byte, int(offset)+len(name)*2)
	info := (*fileRenameInfo)(unsafe.Pointer(&buf[0]))
	info.Flags = renameReplaceIfExists | renamePOSIXSemantics
	info.FileNameLength = uint32((len(name) - 1) * 2)
	copy(unsafe.Slice((*uint16)(unsafe.Pointer(&buf[offset])), len(name)), name)
	ok, _, callErr := setFileInformationByHandle.Call(
		uintptr(handle), fileRenameInfoEx, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if ok == 0 {
		return callErr
	}
	return nil
}
