package runner

import (
	"context"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// Tests replace this to model ReFS, where two entries can share a 64-bit index.
var statWorkspaceEntry = confined.StatPath

// PrepareDesktopWorkspace copies the installed bundle into app-owned storage before
// setup or saved-state writes, using the ownership markers recognized by uninstall.
func PrepareDesktopWorkspace(ctx context.Context, sourceRoot, appDataDir, usersRoot string) (string, string, error) {
	return PrepareDesktopWorkspaceChecked(ctx, sourceRoot, appDataDir, usersRoot, nil)
}

// PrepareDesktopWorkspaceChecked is PrepareDesktopWorkspace with a check of the
// folders it chose. If beforeWrite fails, nothing has been written.
func PrepareDesktopWorkspaceChecked(ctx context.Context, sourceRoot, appDataDir, usersRoot string, beforeWrite func(folders ...string) error) (string, string, error) {
	manifest, err := LoadManifestFromRootWithOptions(ctx, sourceRoot, nil)
	if err != nil {
		return "", "", manifestFolderDiagnostic(sourceRoot, err)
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
	if beforeWrite != nil {
		if err := beforeWrite(usersRoot, workspaceRoot); err != nil {
			return "", "", err
		}
	}
	if err := prepareBundleWorkspaceCopy(manifest, sourceRoot, workspaceRoot); err != nil {
		return "", "", err
	}
	if err := migrateLegacyDesktopState(ctx, manifest, usersRoot, workspaceRoot); err != nil {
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
	if len(entries) != 0 && !isManagedWorkspaceDir(root) && !isRetainedWorkspaceDir(root) {
		return fmt.Errorf("refusing to reuse non-empty unmanaged bundle workspace: %s", root)
	}
	return nil
}

// prepareBundleWorkspaceCopy publishes a first copy only after it is complete and
// marked. Existing nonempty workspaces must be approved by the caller's guard.
func prepareBundleWorkspaceCopy(manifest *BundleManifest, sourceRoot, workspaceRoot string) error {
	same, err := bundleWorkspaceRootsSame(sourceRoot, workspaceRoot)
	if err != nil {
		return err
	}
	entries, err := os.ReadDir(workspaceRoot)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if same || len(entries) != 0 {
		if err := syncBundleSourceToWorkspace(manifest, sourceRoot, workspaceRoot); err != nil {
			return err
		}
		return os.WriteFile(filepath.Join(workspaceRoot, workspaceSentinelFileName), []byte(workspaceSentinelContents), 0o644)
	}

	if err := os.MkdirAll(filepath.Dir(workspaceRoot), 0o755); err != nil {
		return err
	}
	staging, err := os.MkdirTemp(filepath.Dir(workspaceRoot), "."+filepath.Base(workspaceRoot)+"-init-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(staging) // Only the private directory created by this call.
	if err := syncBundleSourceToWorkspace(manifest, sourceRoot, staging); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(staging, workspaceSentinelFileName), []byte(workspaceSentinelContents), 0o644); err != nil {
		return err
	}
	if err := os.Chmod(staging, 0o755); err != nil {
		return err
	}
	// Remove only an empty destination, never data created while copying. This
	// also permits publishing over an existing empty directory on Windows.
	entries, err = os.ReadDir(workspaceRoot)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if len(entries) != 0 {
		return fmt.Errorf("bundle workspace became non-empty during initialization: %s", workspaceRoot)
	}
	if err == nil {
		if err := os.Remove(workspaceRoot); err != nil {
			return err
		}
	}
	return os.Rename(staging, workspaceRoot)
}

// bundleWorkspaceRootsSame resolves physical identity before any writes. Resolve
// the existing ancestor of an absent destination too, including symlink aliases.
func bundleWorkspaceRootsSame(sourceRoot, workspaceRoot string) (bool, error) {
	source, err := filepath.Abs(sourceRoot)
	if err != nil {
		return false, err
	}
	source, err = filepath.EvalSymlinks(source)
	if err != nil {
		return false, err
	}
	workspace, err := filepath.Abs(workspaceRoot)
	if err != nil {
		return false, err
	}
	ancestor := workspace
	var missing []string
	for {
		_, err := os.Lstat(ancestor)
		if err == nil {
			break
		}
		if !os.IsNotExist(err) || filepath.Dir(ancestor) == ancestor {
			return false, err
		}
		missing = append(missing, filepath.Base(ancestor))
		ancestor = filepath.Dir(ancestor)
	}
	ancestor, err = filepath.EvalSymlinks(ancestor)
	if err != nil {
		return false, err
	}
	workspace = ancestor
	for i := len(missing) - 1; i >= 0; i-- {
		workspace = filepath.Join(workspace, missing[i])
	}
	sourceMeta, err := statWorkspaceEntry(source, true)
	if err != nil {
		return false, err
	}
	workspaceMeta, err := statWorkspaceEntry(workspace, true)
	workspaceExists := err == nil
	if err != nil && !os.IsNotExist(err) {
		return false, err
	}
	if workspaceExists && sourceMeta.MayBeSameObject(workspaceMeta) {
		return true, nil
	}
	for _, pair := range []struct {
		path   string
		root   confined.FileMeta
		exists bool
	}{{workspace, sourceMeta, true}, {source, workspaceMeta, workspaceExists}} {
		if !pair.exists {
			continue
		}
		for dir := filepath.Dir(pair.path); ; dir = filepath.Dir(dir) {
			meta, err := statWorkspaceEntry(dir, true)
			if err != nil && !os.IsNotExist(err) {
				return false, err
			}
			if err == nil && meta.MayBeSameObject(pair.root) {
				return false, fmt.Errorf("bundle source and workspace overlap: %s and %s", sourceRoot, workspaceRoot)
			}
			if filepath.Dir(dir) == dir {
				break
			}
		}
	}
	return false, nil
}

func syncBundleSourceToWorkspace(manifest *BundleManifest, sourceRoot, workspaceRoot string) error {
	same, err := bundleWorkspaceRootsSame(sourceRoot, workspaceRoot)
	if err != nil || same {
		return err
	}
	// A seed spelled State.json can name the user's state.json on Windows
	// and macOS. Compare existing entries by identity before replacing any.
	protected := preservedWorkspaceNames(manifest, workspaceRoot)
	var preserved []confined.FileMeta
	for name := range protected {
		meta, err := statWorkspaceEntry(filepath.Join(workspaceRoot, name), false)
		if err == nil {
			preserved = append(preserved, meta)
		} else if !os.IsNotExist(err) {
			return err
		}
	}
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
		if meta, err := statWorkspaceEntry(dst, false); err == nil {
			_, exact := protected[name]
			if exact || slices.ContainsFunc(preserved, meta.MayBeSameObject) {
				continue
			}
		} else if !os.IsNotExist(err) {
			return err
		}
		src := filepath.Join(sourceRoot, name)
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
		// Packaged seeds may be read-only; the managed copy must allow setup writes.
		if err := os.MkdirAll(dst, info.Mode().Perm()|0o700); err != nil {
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
	if !info.Mode().IsRegular() {
		return fmt.Errorf("cannot copy nonregular file %s", src)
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
	root, err := confined.CanonicalRoot(workspaceRoot)
	if err != nil {
		return
	}
	scriptsDir := filepath.Join(root, "scripts")
	_ = filepath.WalkDir(scriptsDir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || !d.Type().IsRegular() || !strings.HasSuffix(strings.ToLower(d.Name()), ".sh") {
			return nil
		}
		rel, err := filepath.Rel(scriptsDir, p)
		if err != nil {
			return nil
		}
		if f, meta, err := confined.OpenRegularInDirNoFollow(scriptsDir, filepath.ToSlash(rel), false); err == nil {
			_ = f.Chmod(meta.Mode.Perm() | 0o755)
			_ = f.Close()
		}
		return nil
	})
}
