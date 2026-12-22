package library

import (
	"errors"
	"os"
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func configuredRootName(opts Options, root string) string {
	for _, raw := range append(append([]string(nil), opts.AllowedRoots...), opts.MyGenomesRoot) {
		if normalizeConfiguredPath(raw) == root {
			return raw
		}
	}
	return root
}

// diagnoseRootFailure only inspects metadata after the existing no-follow open
// failed. The first link's text is advice, never an approved root or an opened target.
func diagnoseRootFailure(raw string, cause error) LibraryRootDiagnostic {
	d := LibraryRootDiagnostic{Root: raw, Reason: "unreadable"}
	if errors.Is(cause, os.ErrNotExist) {
		d.Reason = "missing"
	}
	root := normalizeConfiguredPath(raw)
	if root == "" || IsNetworkPath(root) {
		return d
	}
	volume := filepath.VolumeName(root)
	current := volume + string(filepath.Separator)
	parts := strings.Split(strings.TrimPrefix(root, current), string(filepath.Separator))
	for i, part := range parts {
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if err != nil {
			return d
		}
		if info.Mode()&os.ModeSymlink == 0 {
			continue
		}
		d.Reason = "link"
		target, err := os.Readlink(current)
		if err == nil && target != "" && !IsNetworkPath(target) && !isDeviceLinkTarget(target) {
			if !filepath.IsAbs(target) {
				target = filepath.Join(filepath.Dir(current), target)
			}
			d.SuggestedFolder = filepath.Join(append([]string{target}, parts[i+1:]...)...)
		}
		return d
	}
	return d
}

// FolderDiagnostic explains a refused folder without changing admission rules.
func FolderDiagnostic(path string) *LibraryRootDiagnostic {
	dir, err := confined.OpenDirNoFollow(normalizeConfiguredPath(path))
	if err == nil {
		_ = dir.Close()
		return nil
	}
	d := diagnoseRootFailure(path, err)
	return &d
}

// Matches serve.py's _uncreated_workspace_root for confined (link-free) paths.
// A missing external drive, the workspace itself, or a missing workspace is not
// an uncreated workspace folder. Shared fixtures keep both implementations aligned.
func uncreatedWorkspaceRoot(root, workspace string) bool {
	if workspace == "" || root == workspace || !isPathWithinRoot(root, workspace) {
		return false
	}
	fd, err := confined.OpenDirNoFollow(workspace)
	if err != nil {
		return false
	}
	_ = fd.Close()
	return true
}
