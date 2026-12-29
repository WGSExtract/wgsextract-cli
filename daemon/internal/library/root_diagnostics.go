package library

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// A scan root need not be a filesystem root. An ordinary user folder named
// lost+found still needs a warning, as does an I/O failure at any depth.
func unreadableLostFound(ctx context.Context, path string, err error) bool {
	if !errors.Is(err, os.ErrPermission) || filepath.Base(path) != "lost+found" || !filepath.IsAbs(path) {
		return false
	}
	parent := filepath.Dir(path)
	return filepath.Dir(parent) == parent || mountedFilesystemRoot(ctx, parent)
}

// These drive-owned folders are not library inputs. Skip them before stat,
// which may itself be denied, but do not hide same-named user subfolders.
func driveSystemEntry(parent, name string) bool {
	parent = filepath.Clean(parent)
	return filepath.IsAbs(parent) && filepath.Dir(parent) == parent &&
		(strings.EqualFold(name, "System Volume Information") || strings.EqualFold(name, "$RECYCLE.BIN"))
}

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
	if link, target := confined.RootLinkHint(root); link != "" {
		d.Reason = "link"
		d.SuggestedFolder = target
	}
	return d
}

// Matches serve.py's uncreated-workspace condition for the configured My Genomes
// library only. Other allowed scan roots do not receive this exception.
func uncreatedMyGenomesRoot(root, myGenomesRoot, workspace string) bool {
	if myGenomesRoot == "" || PathKey(root) != PathKey(myGenomesRoot) ||
		workspace == "" || PathKey(root) == PathKey(workspace) || !isPathWithinRoot(root, workspace) {
		return false
	}
	fd, err := confined.OpenDirNoFollow(workspace)
	if err != nil {
		return false
	}
	_ = fd.Close()
	return true
}

// A denied child's ACL can change without changing the parent directory stamp.
func validateDeniedStats(dir *os.File, names []string) bool {
	for _, name := range names {
		if _, err := confined.StatChildNoFollow(dir, name); !errors.Is(err, os.ErrPermission) {
			return false
		}
	}
	return true
}
