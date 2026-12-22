package library

import (
	"errors"
	"os"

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
