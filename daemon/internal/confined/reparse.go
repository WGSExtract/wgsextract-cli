package confined

// Windows file attribute and reparse tag constants shared across platform code and tests.
const (
	WindowsAttrDirectory        uint32 = 0x00000010
	WindowsAttrReparsePoint     uint32 = 0x00000400
	WindowsAttrOffline          uint32 = 0x00001000
	WindowsAttrRecallOnOpen     uint32 = 0x00040000
	WindowsAttrRecallOnData     uint32 = 0x00400000
	WindowsCloudOfflineMask     uint32 = WindowsAttrOffline | WindowsAttrRecallOnOpen | WindowsAttrRecallOnData
	WindowsReparseNameSurrogate uint32 = 0x20000000
)

// IsWindowsReparseLinkTag reports whether a Windows reparse tag is unknown (0) or identifies
// a name surrogate (symlink, mount point/junction, etc.), matching core/paths.py:is_reparse_link_tag().
func IsWindowsReparseLinkTag(tag uint32) bool {
	return tag == 0 || (tag&WindowsReparseNameSurrogate) != 0
}

// ClassifyWindowsFileMeta classifies a Windows handle's file attributes and reparse tag into
// (isRegular, isDir, isSymlink, isOnlineOnly). Non-surrogate cloud reparse tags (such as
// OneDrive Files On-Demand) are distinguished from symlinks/junctions and unknown tags (tag == 0),
// which always fail closed as isSymlink=true.
func ClassifyWindowsFileMeta(attrs, reparseTag uint32, isDisk bool) (isRegular, isDir, isSymlink, isOnlineOnly bool) {
	if (attrs & WindowsAttrReparsePoint) != 0 {
		if IsWindowsReparseLinkTag(reparseTag) {
			return false, false, true, false
		}
	}
	isDir = (attrs & WindowsAttrDirectory) != 0
	isRegular = isDisk && !isDir
	isOnlineOnly = isRegular && (attrs&WindowsCloudOfflineMask) != 0
	return isRegular, isDir, false, isOnlineOnly
}
