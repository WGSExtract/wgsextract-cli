package library

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

var (
	storageNetworkFS = map[string]struct{}{
		"afs":            {},
		"ceph":           {},
		"cifs":           {},
		"davfs":          {},
		"fuse.davfs":     {},
		"fuse.glusterfs": {},
		"fuse.sshfs":     {},
		"glusterfs":      {},
		"nfs":            {},
		"nfs4":           {},
		"smb":            {},
		"smb2":           {},
		"smb3":           {},
		"smbfs":          {},
		"sshfs":          {},
	}
	storageCloudFS = map[string]struct{}{
		"fuse.drivefs": {},
	}
	storageCloudNameRe = regexp.MustCompile(
		`^(?i)(?:onedrive(?: - .+)?|dropbox(?: \(.+\)|-.+)?|google drive(?: - .+)?|googledrive(?:-.+)?|icloud ?drive)$`,
	)
)

func isCloudPathParts(parts []string) bool {
	lower := make([]string, len(parts))
	for i, p := range parts {
		lower[i] = strings.ToLower(p)
		if storageCloudNameRe.MatchString(lower[i]) {
			return true
		}
	}
	for i := 0; i+1 < len(lower); i++ {
		if lower[i] == "library" && (lower[i+1] == "mobile documents" || lower[i+1] == "cloudstorage") {
			return true
		}
	}
	return false
}

// ExpandHomePath expands a leading "~" path prefix using os.UserHomeDir.
func ExpandHomePath(p string) string {
	if p == "~" || strings.HasPrefix(p, "~/") || strings.HasPrefix(p, `~\`) {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			rest := strings.TrimPrefix(p, "~")
			rest = strings.TrimLeft(rest, `/\`)
			if rest == "" {
				return home
			}
			return filepath.Join(home, rest)
		}
	}
	return p
}

// StorageClassifier caches the host mount table once so repeated locality checks during
// a scan do not re-read /proc/self/mountinfo or re-invoke /sbin/mount per directory.
type StorageClassifier struct {
	mounts map[string]string
}

// NewStorageClassifier loads the cached host mount table without touching any target path.
func NewStorageClassifier(ctx context.Context) (*StorageClassifier, error) {
	if ctx != nil {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
	}
	return newStorageClassifierPlatform(ctx)
}

// Classify classifies one path as "" (local), "cloud", or "network" using the
// cross-platform heuristics from src/wgsextract_cli/core/storage_placement.py without
// traversing or hydrating the selected directory.
func (c *StorageClassifier) Classify(ctx context.Context, p string) (string, error) {
	if ctx != nil {
		if err := ctx.Err(); err != nil {
			return "", err
		}
	}
	return c.classifyPlatform(p), nil
}

// ClassifyStoragePaths classifies each path as "", "cloud", or "network" using the
// cross-platform heuristics from src/wgsextract_cli/core/storage_placement.py without
// traversing or hydrating the selected directories.
func ClassifyStoragePaths(ctx context.Context, paths []string) ([]string, error) {
	c, err := NewStorageClassifier(ctx)
	if err != nil {
		return nil, err
	}
	out := make([]string, len(paths))
	for i, raw := range paths {
		kind, cerr := c.Classify(ctx, raw)
		if cerr != nil {
			return nil, cerr
		}
		out[i] = kind
	}
	return out, nil
}
