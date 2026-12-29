//go:build windows

package confined

import (
	"errors"
	"os"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

// RepairReadOnlyFileInDir changes only READONLY on a local, single-link file.
// record persists a migration marker before the handle is closed. A failed
// marker write restores the attribute so a later start can retry the repair.
func RepairReadOnlyFileInDir(parent *os.File, name string, record func() error) (bool, error) {
	if parent == nil || strings.ContainsRune(name, ':') {
		return false, ErrOutsideRoot
	}
	if err := validateSingleName(name); err != nil {
		return false, err
	}
	if err := verifyWindowsLocalParent(parent); err != nil {
		return false, err
	}
	// Unlike config readers, this mutation handle excludes replacement until
	// the marker commits or rollback restores the attributes on this object.
	// Config repair holds the same settings lock as config saves, so those
	// writers wait for repair rather than opening a competing rename handle.
	const fileWriteAttributes = 0x100
	h, err := ntOpenRelativeNoFollow(syscall.Handle(parent.Fd()), name,
		ntSynchronize|ntFileReadAttributes|fileWriteAttributes, ntFileShareRead,
		ntFileNonDirectoryFile|ntFileOpenReparsePoint|ntFileSynchronousIO, false)
	runtime.KeepAlive(parent)
	if err != nil {
		return false, err
	}
	defer syscall.CloseHandle(h)
	meta, err := metaFromHandle(h)
	if err != nil {
		return false, err
	}
	if meta.IsSymlink || !meta.IsRegular || meta.Nlink != 1 {
		return false, ErrNotRegular
	}
	if meta.IsOnlineOnly || meta.IsCloudPlaceholder {
		return false, ErrOnlineOnly
	}
	var info fileBasicInfo
	r, _, err := procGetFileInformationByHandleE.Call(uintptr(h), winFileBasicInfoClass,
		uintptr(unsafe.Pointer(&info)), unsafe.Sizeof(info))
	if r == 0 {
		return false, err
	}
	original := info.FileAttributes
	changed := original&syscall.FILE_ATTRIBUTE_READONLY != 0
	set := func(attrs uint32) error {
		if attrs == 0 {
			attrs = syscall.FILE_ATTRIBUTE_NORMAL
		}
		// Zero timestamps leave them unchanged.
		basic := fileBasicInfo{FileAttributes: attrs}
		r, _, err := procSetFileInformationByHandle.Call(uintptr(h), winFileBasicInfoClass,
			uintptr(unsafe.Pointer(&basic)), unsafe.Sizeof(basic))
		if r == 0 {
			return err
		}
		return nil
	}
	if changed {
		if err := set(original &^ syscall.FILE_ATTRIBUTE_READONLY); err != nil {
			return false, err
		}
	}
	if record != nil {
		if err := record(); err != nil {
			if changed {
				err = errors.Join(err, set(original))
			}
			return false, err
		}
	}
	return changed, nil
}

func verifyWindowsLocalParent(parent *os.File) error {
	verified, err := OpenDirNoFollow(parent.Name())
	if err != nil {
		return err
	}
	defer verified.Close()
	want, err := FileHandleMeta(parent)
	if err != nil {
		return err
	}
	got, err := FileHandleMeta(verified)
	if err != nil {
		return err
	}
	if !want.SameObject(got) {
		return ErrUnknownIdentity
	}
	return nil
}
