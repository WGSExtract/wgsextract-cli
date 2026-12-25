package confined

import "strings"

const (
	winAttrDirectory    uint32 = 0x10
	winAttrReparsePoint uint32 = 0x400
	winAttrOffline      uint32 = 0x1000
	winAttrRecallOnOpen uint32 = 0x40000
	winAttrRecallOnData uint32 = 0x400000
	winCloudOfflineMask uint32 = winAttrOffline | winAttrRecallOnOpen | winAttrRecallOnData

	// NT access rights for confined Windows directory handles.
	// FILE_READ_ATTRIBUTES is required by GetFileInformationByHandle /
	// GetFileInformationByHandleEx(FileBasicInfo); without it, FileHandleMeta
	// fails with ERROR_ACCESS_DENIED on every opened directory.
	winNtSynchronize        uint32 = 0x00100000
	winNtFileListDirectory  uint32 = 0x00000001
	winNtFileTraverse       uint32 = 0x00000020
	winNtFileReadAttributes uint32 = 0x00000080
	winNtDirReadAccess      uint32 = winNtSynchronize | winNtFileListDirectory | winNtFileTraverse | winNtFileReadAttributes

	// STATUS_REPARSE_POINT_ENCOUNTERED: OBJ_DONT_REPARSE stopped at a link.
	ntStatusReparsePointEncountered uint32 = 0xC000050B

	// Win32 reparse tag constants (<winnt.h>).
	winReparseTagNameSurrogateBit uint32 = 0x20000000
	winReparseTagMountPoint       uint32 = 0xA0000003
	winReparseTagSymlink          uint32 = 0xA000000C
	winReparseTagCloudBase        uint32 = 0x9000001A
	winReparseTagCloudMask        uint32 = 0x0000F000
)

// isWindowsCloudReparseTag reports whether tag is one of the Windows Cloud Filter
// reparse tags (IO_REPARSE_TAG_CLOUD through IO_REPARSE_TAG_CLOUD_F:
// 0x9000001A..0x9000F01A). Unknown (0), name-surrogate (symlinks, mount points/
// junctions), and non-cloud reparse tags are rejected.
func isWindowsCloudReparseTag(tag uint32) bool {
	if tag == 0 || (tag&winReparseTagNameSurrogateBit) != 0 {
		return false
	}
	return (tag &^ winReparseTagCloudMask) == winReparseTagCloudBase
}

// isWindowsDisallowedReparse reports whether a Win32 object carries
// FILE_ATTRIBUTE_REPARSE_POINT with a link, redirection, unknown, or non-cloud
// reparse tag that confined traversal must refuse.
func isWindowsDisallowedReparse(attrs, reparseTag uint32) bool {
	if (attrs & winAttrReparsePoint) == 0 {
		return false
	}
	return !isWindowsCloudReparseTag(reparseTag)
}

// classifyWindowsFileMeta classifies a Windows handle's file type and cloud
// offline status from GetFileType and FileAttributeTagInfo attributes/tag.
//
// Hydrated Cloud Filter files (IO_REPARSE_TAG_CLOUD* without offline/recall
// attributes) classify as regular non-symlink local files. Dehydrated cloud
// placeholders classify as regular with isOnlineOnly=true so callers can report
// them as online-only and refuse opening data without consent. Symlinks,
// junctions, and unknown/non-cloud reparse points classify as isSymlink=true
// and neither regular nor directory.
func classifyWindowsFileMeta(isDisk bool, attrs, reparseTag uint32) (isRegular, isDir, isSymlink, isOnlineOnly bool) {
	disallowedReparse := isWindowsDisallowedReparse(attrs, reparseTag)
	rawDir := (attrs & winAttrDirectory) != 0
	isSymlink = disallowedReparse
	isDir = rawDir && !disallowedReparse
	isRegular = isDisk && !rawDir && !disallowedReparse
	isOnlineOnly = isRegular && (attrs&winCloudOfflineMask) != 0
	return isRegular, isDir, isSymlink, isOnlineOnly
}

func isASCIIAlpha(b byte) bool {
	return (b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z')
}

// parseWindowsLocalDirPath validates and splits an absolute local Windows drive
// directory path (e.g. `D:\a\lib`, `d:/a/lib`, `\\?\D:\a\lib`, or `D:\`) into
// its drive anchor (`D:\`) and relative path segments without accepting UNC,
// device, relative, dot/dotdot, NUL, or alternate-data-stream paths.
func parseWindowsLocalDirPath(raw string) (anchor string, segments []string, err error) {
	if raw == "" || strings.ContainsRune(raw, 0) {
		return "", nil, ErrOutsideRoot
	}
	trimmed := raw
	if strings.HasPrefix(trimmed, `\\?\`) {
		trimmed = trimmed[4:]
	}
	if len(trimmed) < 3 || !isASCIIAlpha(trimmed[0]) || trimmed[1] != ':' || (trimmed[2] != '\\' && trimmed[2] != '/') {
		return "", nil, ErrOutsideRoot
	}
	anchor = trimmed[:2] + `\`
	rest := strings.ReplaceAll(trimmed[3:], "/", `\`)
	rest = strings.Trim(rest, `\`)
	if rest == "" {
		return anchor, nil, nil
	}
	parts := strings.Split(rest, `\`)
	segments = make([]string, 0, len(parts))
	for _, seg := range parts {
		if seg == "" || seg == "." || seg == ".." || strings.ContainsRune(seg, ':') {
			return "", nil, ErrOutsideRoot
		}
		segments = append(segments, seg)
	}
	return anchor, segments, nil
}

// windowsDriveDeviceRoot returns the root folder of the volume device a drive
// letter maps to (`\Device\HarddiskVolume2` gives `\Device\HarddiskVolume2\`).
// Only a single device name is accepted: SUBST drives (`\??\C:\folder`) and
// network redirectors map to a longer path that may itself cross a link.
func windowsDriveDeviceRoot(target string) (string, bool) {
	name, ok := strings.CutPrefix(target, `\Device\`)
	if !ok || name == "" || strings.ContainsAny(name, "\\/:;\x00") {
		return "", false
	}
	return target + `\`, true
}

// openWindowsDriveAnchor opens a drive root (`C:\`) without following links.
//
// `\??\C:` is itself an Object Manager symbolic link to the volume device.
// Windows Server 2019 and Windows 10 1809 (build 17763) count that as a reparse
// under OBJ_DONT_REPARSE and refuse every drive-letter path. Only then, look up
// the device and open its root with the same flag, so links stay refused.
//
// open must always apply OBJ_DONT_REPARSE, and returns the raw NTSTATUS.
func openWindowsDriveAnchor[H any](
	anchor string,
	open func(ntPath string) (h H, status uint32, err error),
	queryDevice func(drive string) (string, error),
) (H, error) {
	h, status, err := open(`\??\` + anchor)
	if err == nil || status != ntStatusReparsePointEncountered {
		return h, err
	}
	target, queryErr := queryDevice(strings.TrimSuffix(anchor, `\`))
	if queryErr != nil {
		return h, err
	}
	deviceRoot, ok := windowsDriveDeviceRoot(target)
	if !ok {
		return h, err
	}
	h, _, err = open(deviceRoot)
	return h, err
}
