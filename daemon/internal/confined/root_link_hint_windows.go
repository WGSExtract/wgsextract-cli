//go:build windows

package confined

import (
	"os"
	"path/filepath"
	"syscall"
)

// RootLinkHint describes the first linked component for a local error message.
// It reads the stored target without following it. The returned path is only a
// display hint: callers must never retry a confined read through this path.
func RootLinkHint(root string) (link, target string) {
	absolute, err := filepath.Abs(root)
	if err != nil {
		return "", ""
	}
	anchor, segments, err := parseWindowsLocalDirPath(absolute)
	if err != nil || !isLocalDriveAnchor(anchor) {
		return "", ""
	}
	current := anchor
	for i, segment := range segments {
		current = filepath.Join(current, segment)
		info, err := os.Lstat(current)
		if err != nil {
			return "", ""
		}
		attributes, ok := info.Sys().(*syscall.Win32FileAttributeData)
		if !ok || attributes.FileAttributes&winAttrReparsePoint == 0 {
			continue
		}
		stored, err := os.Readlink(current)
		// Only a plain absolute DOS path can be shown as the one-level target.
		// Never query the target, including when it names another local link.
		if err != nil || len(stored) < 3 || !isASCIIAlpha(stored[0]) || stored[1] != ':' || (stored[2] != '\\' && stored[2] != '/') {
			return current, ""
		}
		return current, filepath.Join(append([]string{stored}, segments[i+1:]...)...)
	}
	return "", ""
}
