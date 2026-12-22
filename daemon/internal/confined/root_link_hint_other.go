//go:build !windows

package confined

import (
	"os"
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// RootLinkHint reads the first link's stored target for a local display hint.
// Targets are never opened or approved. Every lookup is relative to a pinned,
// no-follow parent, so replacing an ancestor cannot redirect the inspection.
func RootLinkHint(root string) (link, target string) {
	return rootLinkHint(root, StatChildNoFollow)
}

func rootLinkHint(root string, statChild func(*os.File, string) (FileMeta, error)) (link, target string) {
	if !filepath.IsAbs(root) || strings.HasPrefix(root, "//") || strings.ContainsRune(root, 0) {
		return "", ""
	}
	_ = dataless.WithoutMaterialization(func() error {
		current := string(filepath.Separator)
		parent, err := OpenDirNoFollow(current)
		if err != nil {
			return nil
		}
		defer func() { _ = parent.Close() }()
		parts := strings.Split(strings.TrimPrefix(filepath.Clean(root), current), string(filepath.Separator))
		for i, part := range parts {
			if part == "" {
				return nil
			}
			meta, err := statChild(parent, part)
			if err != nil {
				return nil
			}
			if meta.IsSymlink {
				link = filepath.Join(current, part)
				stored, err := ReadlinkChild(parent, part)
				if err != nil || stored == "" || strings.HasPrefix(stored, "//") || strings.HasPrefix(stored, `\`) {
					return nil
				}
				if !filepath.IsAbs(stored) {
					stored = filepath.Join(current, stored)
				}
				target = filepath.Join(append([]string{stored}, parts[i+1:]...)...)
				return nil
			}
			if !meta.IsDir || i == len(parts)-1 {
				return nil
			}
			child, err := OpenChildDirNoFollow(parent, part)
			if err != nil {
				return nil
			}
			_ = parent.Close()
			parent = child
			current = filepath.Join(current, part)
		}
		return nil
	})
	return link, target
}
