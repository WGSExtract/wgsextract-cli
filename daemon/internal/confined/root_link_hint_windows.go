//go:build windows

package confined

import (
	"os"
	"path/filepath"
	"syscall"
)

// RootLinkHint describes the first linked component for a local error message.
// Parents and the link are pinned by no-follow handles; no target is opened.
// The result is only a display hint, never a path for retrying a confined read.
func RootLinkHint(root string) (link, target string) {
	absolute, err := filepath.Abs(root)
	if err != nil {
		return "", ""
	}
	anchor, segments, err := parseWindowsLocalDirPath(absolute)
	if err != nil {
		return "", ""
	}
	parent, err := OpenDirNoFollow(anchor)
	if err != nil {
		return "", ""
	}
	defer parent.Close()
	return rootLinkHintFromDir(parent, anchor, segments)
}

// parent is borrowed. Subsequent directories are owned by this walk.
func rootLinkHintFromDir(parent *os.File, current string, segments []string) (link, target string) {
	var owned *os.File
	defer func() {
		if owned != nil {
			_ = owned.Close()
		}
	}()
	for i, segment := range segments {
		if validateSingleName(segment) != nil {
			return "", ""
		}
		handle, _, err := ntOpenHandleRaw(
			syscall.Handle(parent.Fd()), segment, winNtDirReadAccess,
			ntFileShareRead|ntFileShareWrite|ntFileShareDelete,
			ntFileDirectoryFile|ntFileSynchronousIO|ntFileOpenReparsePoint, false,
		)
		if err != nil {
			return "", ""
		}
		child := os.NewFile(uintptr(handle), filepath.Join(current, segment))
		info, err := queryFileAttributeTagInfo(handle)
		if err != nil {
			_ = child.Close()
			return "", ""
		}
		current = filepath.Join(current, segment)
		if info.FileAttributes&winAttrReparsePoint != 0 {
			if info.ReparseTag != winReparseTagSymlink && info.ReparseTag != winReparseTagMountPoint {
				_ = child.Close()
				return "", ""
			}
			stored := readLinkHintTarget(handle)
			_ = child.Close()
			if stored == "" {
				return current, ""
			}
			return current, filepath.Join(append([]string{stored}, segments[i+1:]...)...)
		}
		if owned != nil {
			_ = owned.Close()
		}
		owned, parent = child, child
	}
	return "", ""
}

func readLinkHintTarget(handle syscall.Handle) string {
	buffer := make([]byte, syscall.MAXIMUM_REPARSE_DATA_BUFFER_SIZE)
	var returned uint32
	if err := syscall.DeviceIoControl(handle, syscall.FSCTL_GET_REPARSE_POINT, nil, 0,
		&buffer[0], uint32(len(buffer)), &returned, nil); err != nil || returned > uint32(len(buffer)) {
		return ""
	}
	return reparseLinkHintTarget(buffer[:returned])
}
