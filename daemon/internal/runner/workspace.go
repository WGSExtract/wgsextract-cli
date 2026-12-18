package runner

import (
	"context"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// PrepareDesktopWorkspace copies the installed bundle into app-owned storage before
// setup or saved-state writes, using the ownership markers recognized by uninstall.
func PrepareDesktopWorkspace(ctx context.Context, sourceRoot, appDataDir, usersRoot string) (string, string, error) {
	manifest, err := LoadManifestFromRootWithOptions(ctx, sourceRoot, nil)
	if err != nil {
		return "", "", err
	}
	workspaceRoot := filepath.Join(appDataDir, "BundleWorkspaces", SafePathComponent(manifest.ID))
	if err := assertAdoptableDesktopWorkspace(workspaceRoot); err != nil {
		return "", "", err
	}
	if usersRoot == "" {
		usersRoot, err = ResolveUsersWorkspaceForUninstall(manifest, appDataDir)
		if err != nil {
			return "", "", err
		}
		if usersRoot == "" {
			usersRoot = workspaceRoot
		}
	}
	if err := os.MkdirAll(workspaceRoot, 0o755); err != nil {
		return "", "", err
	}
	if filepath.Clean(sourceRoot) != filepath.Clean(workspaceRoot) {
		if err := syncBundleSourceToWorkspace(manifest, sourceRoot, workspaceRoot); err != nil {
			return "", "", err
		}
	}
	if err := migrateLegacyDesktopState(ctx, manifest, usersRoot, workspaceRoot); err != nil {
		return "", "", err
	}
	if err := os.WriteFile(filepath.Join(workspaceRoot, workspaceSentinelFileName), []byte(workspaceSentinelContents), 0o644); err != nil {
		return "", "", err
	}
	if usersRoot != workspaceRoot {
		if err := os.MkdirAll(usersRoot, 0o755); err != nil {
			return "", "", err
		}
		entries, err := os.ReadDir(usersRoot)
		if err != nil {
			return "", "", err
		}
		// Existing unmarked folders are usable but are not claimed for uninstall.
		if len(entries) == 0 {
			if err := os.WriteFile(filepath.Join(usersRoot, usersWorkspaceSentinelFileName), []byte(usersWorkspaceSentinelContents), 0o644); err != nil {
				return "", "", err
			}
		}
	}
	markBundleScriptsExecutable(workspaceRoot)
	return workspaceRoot, usersRoot, nil
}

func assertAdoptableDesktopWorkspace(root string) error {
	info, err := os.Lstat(root)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("bundle workspace is not a directory: %s", root)
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		return err
	}
	if len(entries) != 0 && !isManagedWorkspaceDir(root) {
		return fmt.Errorf("refusing to reuse non-empty unmanaged bundle workspace: %s", root)
	}
	return nil
}

func syncBundleSourceToWorkspace(manifest *BundleManifest, sourceRoot, workspaceRoot string) error {
	preserved := preservedWorkspaceNames(manifest, workspaceRoot)
	entries, err := os.ReadDir(sourceRoot)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		name := entry.Name()
		if strings.HasPrefix(name, ".") {
			continue
		}
		dst := filepath.Join(workspaceRoot, name)
		if _, keep := preserved[name]; keep {
			if _, serr := os.Stat(dst); serr == nil {
				continue
			}
		}
		src := filepath.Join(sourceRoot, name)
		if name == "state.json" {
			if _, serr := os.Stat(dst); serr == nil {
				continue
			}
		}
		if err := os.RemoveAll(dst); err != nil {
			return err
		}
		if err := copyPathRecursive(src, dst); err != nil {
			return err
		}
	}
	return nil
}

func preservedWorkspaceNames(manifest *BundleManifest, workspaceRoot string) map[string]struct{} {
	out := map[string]struct{}{
		"state.json": {},
		"runtime":    {},
	}
	for _, ctrl := range manifestConfigEditorControls(manifest) {
		if ctrl.ConfigFile == nil || ctrl.ConfigFile.Path == "" {
			continue
		}
		expanded := ExpandPathTokens(ctrl.ConfigFile.Path, workspaceRoot, workspaceRoot, AppSupportDirectory(), "")
		rel, err := filepath.Rel(workspaceRoot, ResolveUserPath(expanded, workspaceRoot))
		if err != nil || strings.HasPrefix(rel, "..") || filepath.IsAbs(rel) {
			continue
		}
		top := strings.Split(filepath.ToSlash(rel), "/")[0]
		if top != "" && top != "." {
			out[top] = struct{}{}
		}
	}
	return out
}

func copyPathRecursive(src, dst string) error {
	info, err := os.Lstat(src)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		target, err := os.Readlink(src)
		if err != nil {
			return err
		}
		return os.Symlink(target, dst)
	}
	if info.IsDir() {
		if err := os.MkdirAll(dst, info.Mode().Perm()); err != nil {
			return err
		}
		entries, err := os.ReadDir(src)
		if err != nil {
			return err
		}
		for _, entry := range entries {
			if err := copyPathRecursive(filepath.Join(src, entry.Name()), filepath.Join(dst, entry.Name())); err != nil {
				return err
			}
		}
		return nil
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, info.Mode().Perm())
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		_ = out.Close()
		return err
	}
	return out.Close()
}

func markBundleScriptsExecutable(workspaceRoot string) {
	if runtime.GOOS == "windows" {
		return
	}
	scriptsDir := filepath.Join(workspaceRoot, "scripts")
	_ = filepath.WalkDir(scriptsDir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if strings.HasSuffix(strings.ToLower(d.Name()), ".sh") {
			if info, serr := d.Info(); serr == nil {
				_ = os.Chmod(p, info.Mode().Perm()|0o755)
			}
		}
		return nil
	})
}
