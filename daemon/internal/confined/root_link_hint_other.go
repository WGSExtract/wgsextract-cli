//go:build !windows

package confined

// RootLinkHint is a Windows junction diagnostic; other platforms keep their errors.
func RootLinkHint(string) (link, target string) { return "", "" }
