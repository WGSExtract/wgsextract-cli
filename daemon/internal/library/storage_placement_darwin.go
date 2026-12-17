//go:build darwin

package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

var runDarwinMount = func(ctx context.Context) ([]byte, error) {
	return exec.CommandContext(ctx, "/sbin/mount").Output()
}

func readDarwinMountTypes(ctx context.Context) (map[string]string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	runCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	out, err := runDarwinMount(runCtx)
	if err != nil {
		return nil, fmt.Errorf("run /sbin/mount: %w", err)
	}
	mounts := make(map[string]string)
	for _, line := range strings.Split(string(out), "\n") {
		idx := strings.LastIndex(line, " (")
		if idx < 0 {
			continue
		}
		mounted := line[:idx]
		options := strings.TrimSuffix(line[idx+2:], ")")
		onIdx := strings.Index(mounted, " on /")
		if onIdx < 0 {
			continue
		}
		target := path.Clean("/" + mounted[onIdx+5:])
		fstype, _, _ := strings.Cut(options, ",")
		if fstype != "" {
			mounts[target] = strings.TrimSpace(fstype)
		}
	}
	if len(mounts) == 0 {
		return nil, errors.New("parse /sbin/mount: no mount entries found")
	}
	return mounts, nil
}

func mountFSTypeForDarwinPath(cleanPath string, mounts map[string]string) string {
	cur := path.Clean("/" + strings.TrimLeft(cleanPath, "/"))
	for {
		if fs, ok := mounts[cur]; ok {
			return fs
		}
		parent := path.Dir(cur)
		if parent == cur {
			break
		}
		cur = parent
	}
	return ""
}

func allLocalAppleMounts(cleanPath string, mounts map[string]string) bool {
	cur := path.Clean("/" + strings.TrimLeft(cleanPath, "/"))
	for {
		fs := mountFSTypeForDarwinPath(cur, mounts)
		if fs != "apfs" && fs != "hfs" {
			return false
		}
		parent := path.Dir(cur)
		if parent == cur {
			return true
		}
		cur = parent
	}
}

func isDarwinICloudHomeFolder(cleanPath string, mounts map[string]string) bool {
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return false
	}
	cleanHome := path.Clean("/" + strings.TrimLeft(home, "/"))
	prefix := cleanHome + "/"
	if !strings.HasPrefix(cleanPath, prefix) {
		return false
	}
	rel := strings.TrimPrefix(cleanPath, prefix)
	top, _, _ := strings.Cut(rel, "/")
	if top != "Desktop" && top != "Documents" {
		return false
	}
	folder := path.Join(cleanHome, top)
	synced := path.Join(cleanHome, "Library/Mobile Documents/com~apple~CloudDocs", top)
	if !allLocalAppleMounts(folder, mounts) || !allLocalAppleMounts(synced, mounts) {
		return false
	}
	homeDir, err := confined.OpenDirNoFollow(cleanHome)
	if err != nil {
		return false
	}
	defer homeDir.Close()
	folderMeta, err := confined.StatChildNoFollow(homeDir, top)
	if err != nil {
		return false
	}
	if folderMeta.IsSymlink {
		if target, rerr := os.Readlink(folder); rerr == nil {
			resolved := target
			if !strings.HasPrefix(resolved, "/") {
				resolved = path.Clean(path.Join(cleanHome, target))
			}
			return isCloudPathParts(strings.Split(strings.TrimPrefix(resolved, "/"), "/"))
		}
		return false
	}
	syncedParent, err := confined.OpenDirNoFollow(path.Dir(synced))
	if err != nil {
		return false
	}
	defer syncedParent.Close()
	syncedMeta, err := confined.StatChildNoFollow(syncedParent, top)
	if err != nil {
		return false
	}
	return folderMeta.IsDir && folderMeta.Dev == syncedMeta.Dev && folderMeta.Ino == syncedMeta.Ino
}

func newStorageClassifierPlatform(ctx context.Context) (*StorageClassifier, error) {
	mounts, err := readDarwinMountTypes(ctx)
	if err != nil {
		return nil, err
	}
	return &StorageClassifier{mounts: mounts}, nil
}

func (c *StorageClassifier) classifyPlatform(raw string) (string, error) {
	expanded := ExpandHomePath(raw)
	clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
	parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
	if isCloudPathParts(parts) {
		return "cloud", nil
	}
	fs := mountFSTypeForDarwinPath(clean, c.mounts)
	if fs == "" {
		return "", errors.New("storage mount table missing filesystem type for path")
	}
	if _, ok := storageNetworkFS[fs]; ok {
		return "network", nil
	}
	if _, ok := storageCloudFS[fs]; ok || isDarwinICloudHomeFolder(clean, c.mounts) {
		return "cloud", nil
	}
	return "", nil
}
