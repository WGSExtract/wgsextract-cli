//go:build darwin

package server

import (
	"context"
	"os"
	"os/exec"
	"path"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func readDarwinMountTypes(ctx context.Context) map[string]string {
	mounts := make(map[string]string)
	runCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	out, err := exec.CommandContext(runCtx, "/sbin/mount").Output()
	if err != nil {
		return mounts
	}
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
	return mounts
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

func classifyStoragePathsPlatform(ctx context.Context, paths []string) ([]string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	mounts := readDarwinMountTypes(ctx)
	out := make([]string, len(paths))
	for i, raw := range paths {
		expanded := expandHomePath(raw)
		clean := path.Clean("/" + strings.TrimLeft(expanded, "/"))
		parts := strings.Split(strings.TrimPrefix(clean, "/"), "/")
		if isCloudPathParts(parts) {
			out[i] = "cloud"
			continue
		}
		fs := mountFSTypeForDarwinPath(clean, mounts)
		if _, ok := storageNetworkFS[fs]; ok {
			out[i] = "network"
		} else if _, ok := storageCloudFS[fs]; ok || isDarwinICloudHomeFolder(clean, mounts) {
			out[i] = "cloud"
		}
	}
	return out, nil
}
