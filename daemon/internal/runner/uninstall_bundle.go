package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	toml "github.com/pelletier/go-toml/v2"
)

const (
	// DefaultAppDataName is the installed desktop app's data folder name.
	DefaultAppDataName = "WGSExtract-gui"
	// DevAppDataName is the checkout/dev run's data folder name.
	DevAppDataName = "WGSExtract-gui-dev"
	// LegacyAppDataName is the pre-0.8.6 app data folder name migrated on startup/uninstall.
	LegacyAppDataName = "dev.guiforcli.web.embed.wgsextract"

	workspaceSentinelFileName       = ".bundle-workspace"
	workspaceSentinelContents       = "WGS Extract GUI workspace\n"
	legacyWorkspaceSentinelContents = "GUI for CLI bundle workspace\n"
	// Retained folders can be resynced, but no longer contain an installed bundle to uninstall.
	retainedWorkspaceSentinelContents = "WGS Extract GUI retained workspace\n"

	usersWorkspaceSentinelFileName = ".users-workspace"
	usersWorkspaceSentinelContents = "WGS Extract users workspace\n"
)

var defaultUsersWorkspaceRe = regexp.MustCompile(`^~/([A-Za-z0-9_][A-Za-z0-9_.-]*)$`)

// BundleUninstallOptions configures RunBundleUninstall.
type BundleUninstallOptions struct {
	AppDataName     string
	PrintWorkspace  bool
	RemoveWorkspace bool
	RemoveAppData   bool
	BundlePath      string
	Stdout          io.Writer
	Stderr          io.Writer
}

// BundleUninstallResult is written to WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE when set.
type BundleUninstallResult struct {
	Status  string               `json:"status"`
	Results []SetupCommandResult `json:"results"`
	Error   string               `json:"error,omitempty"`
	Log     []string             `json:"log"`
}

// LeaveAppImageEnvironment drops environment variable entries pointing into APPDIR
// so system binaries launched during uninstall never load AppImage-bundled libraries.
func LeaveAppImageEnvironment() {
	appDir := os.Getenv("APPDIR")
	if appDir == "" || !strings.HasPrefix(appDir, "/") {
		return
	}
	root := path.Clean(appDir)
	inside := func(entry string) bool {
		if !strings.HasPrefix(entry, "/") {
			return false
		}
		resolved := path.Clean(entry)
		return resolved == root || strings.HasPrefix(resolved, root+"/")
	}
	for _, kv := range os.Environ() {
		key, value, ok := strings.Cut(kv, "=")
		if !ok || !strings.Contains(value, root) {
			continue
		}
		parts := strings.Split(value, ":")
		var kept []string
		for _, entry := range parts {
			if entry != "" && !inside(entry) {
				kept = append(kept, entry)
			}
		}
		if len(kept) > 0 {
			_ = os.Setenv(key, strings.Join(kept, ":"))
		} else {
			_ = os.Unsetenv(key)
		}
	}
}

func userHomeDirForUninstall() string {
	if runtime.GOOS == "windows" {
		if v := os.Getenv("USERPROFILE"); v != "" {
			return v
		}
	} else {
		if v := os.Getenv("HOME"); v != "" {
			return v
		}
	}
	h, _ := os.UserHomeDir()
	return h
}

// AppSupportContainerName returns the sanitized app data folder name.
func AppSupportContainerName() string {
	name := os.Getenv("WGSEXTRACT_GUI_APP_DATA_NAME")
	if name == "" {
		name = DevAppDataName
	}
	return SafePathComponent(name)
}

// MigrateLegacyAppData brings settings.json over from pre-0.8.6 app data when using DefaultAppDataName.
func MigrateLegacyAppData() {
	if AppSupportContainerName() != DefaultAppDataName {
		return
	}
	legacy := filepath.Join(ApplicationSupportDirectory(), LegacyAppDataName)
	legacySettings := filepath.Join(legacy, "settings.json")
	info, err := os.Lstat(legacySettings)
	if err != nil && !os.IsNotExist(err) {
		return
	}
	if err == nil {
		if !info.Mode().IsRegular() {
			return
		}
		data, err := os.ReadFile(legacySettings)
		if err != nil || !persistLegacySettings(AppSupportDirectory(), data) {
			return
		}
		encodedLegacy, _ := json.Marshal(legacy)
		if bytes.Contains(data, bytes.Trim(encodedLegacy, `"`)) {
			return
		}
	}
	if _, err := os.Lstat(filepath.Join(legacy, "BundleWorkspaces")); os.IsNotExist(err) {
		_ = os.RemoveAll(legacy)
	}
}

func persistLegacySettings(appData string, data []byte) bool {
	if err := os.MkdirAll(appData, 0o755); err != nil {
		return false
	}
	if dir, err := os.Lstat(appData); err != nil || !dir.IsDir() {
		return false
	}
	dest := filepath.Join(appData, "settings.json")
	f, err := os.OpenFile(dest, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if os.IsExist(err) {
		info, err := os.Lstat(dest)
		if err != nil || !info.Mode().IsRegular() {
			return false
		}
		saved, err := os.ReadFile(dest)
		return err == nil && bytes.Equal(saved, data)
	}
	if err != nil {
		return false
	}
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err != nil || closeErr != nil {
		_ = os.Remove(dest)
		return false
	}
	return true
}

func isManagedWorkspaceDir(dir string) bool {
	data, err := os.ReadFile(filepath.Join(dir, workspaceSentinelFileName))
	if err != nil {
		return false
	}
	s := string(data)
	return s == workspaceSentinelContents || s == legacyWorkspaceSentinelContents
}

func isRetainedWorkspaceDir(dir string) bool {
	data, err := os.ReadFile(filepath.Join(dir, workspaceSentinelFileName))
	return err == nil && string(data) == retainedWorkspaceSentinelContents
}

func isUsersWorkspaceDir(dir string) bool {
	data, err := os.ReadFile(filepath.Join(dir, usersWorkspaceSentinelFileName))
	if err != nil {
		return false
	}
	return string(data) == usersWorkspaceSentinelContents
}

func readAppSettingsForUninstall(appData string) map[string]any {
	raw, err := os.ReadFile(filepath.Join(appData, "settings.json"))
	if err != nil {
		return map[string]any{}
	}
	var parsed map[string]any
	if err := json.Unmarshal(raw, &parsed); err != nil || parsed == nil {
		return map[string]any{}
	}
	return parsed
}

func bundleSettingPathFromMap(settings map[string]any, key, bundleID string) string {
	tbl, ok := settings[key].(map[string]any)
	if !ok {
		return ""
	}
	raw, ok := tbl[SafePathComponent(bundleID)].(string)
	if !ok || !filepath.IsAbs(raw) {
		return ""
	}
	return raw
}

// ResolveUsersWorkspaceForUninstall computes the bundle's users workspace path without mutating disk.
func ResolveUsersWorkspaceForUninstall(manifest *BundleManifest, appData string) (string, error) {
	declaredRaw := strings.TrimSpace(manifest.DefaultUsersWorkspace)
	if declaredRaw == "" {
		return "", nil
	}
	m := defaultUsersWorkspaceRe.FindStringSubmatch(declaredRaw)
	if len(m) < 2 {
		return "", fmt.Errorf("defaultUsersWorkspace must name one visible folder in the home folder, like ~/my-app: %s", declaredRaw)
	}
	folder := m[1]
	if AppSupportContainerName() == DevAppDataName {
		folder += "-dev"
	}
	declared := filepath.Join(userHomeDirForUninstall(), folder)
	settings := readAppSettingsForUninstall(appData)
	if p := bundleSettingPathFromMap(settings, "usersWorkspaces", manifest.ID); p != "" {
		return p, nil
	}
	if legacyDir, ok := settings["bundleWorkspacesDirectory"].(string); ok && filepath.IsAbs(legacyDir) {
		return filepath.Join(legacyDir, SafePathComponent(manifest.ID)), nil
	}
	if p := bundleSettingPathFromMap(settings, "defaultUsersWorkspaceRoots", manifest.ID); p != "" {
		return p, nil
	}
	if p := bundleSettingPathFromMap(settings, "defaultWorkspaceRoots", manifest.ID); p != "" {
		return p, nil
	}
	return declared, nil
}

func isPathInsideDir(directory, candidate string) bool {
	rel, err := filepath.Rel(directory, candidate)
	if err != nil {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)) && !filepath.IsAbs(rel)
}

func isSameOrInsideAny(folders []string, candidate string) bool {
	for _, f := range folders {
		if isPathInsideDir(f, candidate) {
			return true
		}
	}
	return false
}

func expandUninstallToken(raw, bundleWorkspace, usersWorkspace, appData string) string {
	home := userHomeDirForUninstall()
	ws := usersWorkspace
	if ws == "" {
		ws = bundleWorkspace
	}
	out := raw
	for tok, val := range map[string]string{
		"{{bundleRoot}}":         bundleWorkspace,
		"{{bundleWorkspace}}":    bundleWorkspace,
		"{{usersWorkspace}}":     ws,
		"{{appData}}":            appData,
		"{{applicationSupport}}": appData,
		"{{appConfig}}":          appData,
		"{{home}}":               home,
	} {
		out = strings.ReplaceAll(out, tok, val)
	}
	return ResolveUserPath(out, bundleWorkspace)
}

func collectUsersFoldersForUninstall(manifest *BundleManifest, bundleWorkspace, usersWorkspace, appData string) []string {
	var folders []string
	if usersWorkspace != "" {
		if _, err := os.Stat(usersWorkspace); err == nil {
			if isUsersWorkspaceDir(usersWorkspace) || isManagedWorkspaceDir(usersWorkspace) {
				folders = append(folders, usersWorkspace)
			}
		}
	}
	for _, page := range manifest.Pages {
		for _, sec := range page.Sections {
			for _, ctrl := range sec.Controls {
				if ctrl.Kind != "configEditor" || ctrl.ConfigFile == nil {
					continue
				}
				candidates := make([]string, 0, 1+len(ctrl.ConfigFile.PreviousPaths))
				candidates = append(candidates, expandUninstallToken(ctrl.ConfigFile.Path, bundleWorkspace, usersWorkspace, appData))
				for _, prev := range ctrl.ConfigFile.PreviousPaths {
					candidates = append(candidates, expandUninstallToken(prev, bundleWorkspace, usersWorkspace, appData))
				}
				var configFile string
				for _, cand := range candidates {
					if _, err := os.Stat(cand); err == nil {
						configFile = cand
						break
					}
				}
				if configFile == "" {
					continue
				}
				raw, err := os.ReadFile(configFile)
				if err != nil {
					continue
				}
				var values map[string]any
				if err := toml.Unmarshal(raw, &values); err != nil || values == nil {
					continue
				}
				for _, setting := range ctrl.Settings {
					if setting.Kind != "path" {
						continue
					}
					key := setting.Key
					if key == "" {
						key = setting.ID
					}
					val, ok := values[key].(string)
					if !ok || !filepath.IsAbs(val) {
						continue
					}
					if _, err := os.Stat(val); err != nil {
						continue
					}
					if isPathInsideDir(appData, val) && !isSameOrInsideAny(folders, val) {
						folders = append(folders, val)
					}
				}
			}
		}
	}
	return folders
}

type retainedUninstallPath struct {
	path   string
	reason string
}

type uninstallCleanup struct {
	target   string
	retained []retainedUninstallPath
	lstat    func(*os.Root, string) (os.FileInfo, error)
	reparse  func(*os.File, string) (confined.FileMeta, error)
}

func removeExcept(directory string, kept []string) ([]retainedUninstallPath, error) {
	// Start above the app data folder so even a replaced BundleWorkspaces
	// ancestor cannot redirect cleanup of an individual workspace.
	directory = filepath.Clean(directory)
	base := filepath.Dir(directory)
	if app := AppSupportDirectory(); isPathInsideDir(app, directory) {
		base = filepath.Dir(app)
	}
	rel, err := filepath.Rel(base, directory)
	if err != nil || !filepath.IsLocal(rel) || rel == "." {
		return nil, fmt.Errorf("invalid uninstall path %q", directory)
	}
	parent, err := os.OpenRoot(base)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer parent.Close()
	cleanup := uninstallCleanup{target: directory, lstat: (*os.Root).Lstat, reparse: confined.StatChildNoFollow}
	_, err = cleanup.removeEntry(parent, rel, kept)
	return cleanup.retained, err
}

// removeEntry reports whether the entry must stay. Inspect and remove
// only immediate children of pinned directories, never a multi-component path.
func (c *uninstallCleanup) removeEntry(parent *os.Root, rel string, kept []string) (bool, error) {
	name, rest, ancestor := strings.Cut(rel, string(filepath.Separator))
	childPath := filepath.Join(parent.Name(), name)
	var inside []string
	for _, folder := range kept {
		if isPathInsideDir(childPath, folder) {
			if isPathInsideDir(folder, childPath) {
				return true, nil
			}
			inside = append(inside, folder)
		}
	}
	// Snapshot the ID before Lstat: Windows FileInfo can defer the ID lookup
	// until SameFile, after a replacement has already taken the name.
	dir, err := parent.Open(".")
	if err != nil {
		return false, err
	}
	defer dir.Close()
	original, statErr := confined.StatChildNoFollow(dir, name)
	info, err := c.lstat(parent, name)
	if os.IsNotExist(err) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	// Go reports both junctions and cloud files as non-directory irregular
	// entries. Only unlink a confirmed junction; never open placeholder data.
	if info.Mode()&os.ModeIrregular != 0 {
		meta, err := c.reparse(dir, name)
		if err != nil || !meta.IsJunction || info.IsDir() {
			reason := "unrecognized reparse point"
			if meta.IsCloudPlaceholder {
				reason = "cloud placeholder"
			} else if err != nil {
				reason = err.Error()
			}
			c.retained = append(c.retained, retainedUninstallPath{childPath, reason})
			return true, nil
		}
	}
	if !info.IsDir() {
		// A link to a requested workspace, or to a folder below which data
		// was kept, is the user's route back to that data.
		if ancestor || len(inside) != 0 || (childPath == c.target && info.Mode()&(os.ModeSymlink|os.ModeIrregular) != 0) {
			c.retained = append(c.retained, retainedUninstallPath{childPath, "link or non-directory in the workspace path"})
			return true, nil
		}
		// A locked link is a leftover, not a reason to abandon its siblings.
		err := parent.Remove(name)
		if err != nil && info.Mode()&(os.ModeSymlink|os.ModeIrregular) != 0 {
			c.retained = append(c.retained, retainedUninstallPath{childPath, err.Error()})
			return true, nil
		}
		return false, err
	}
	if statErr != nil {
		return false, statErr
	}
	if !original.IsDir || original.IsSymlink || !original.ObjectID().Valid() {
		return false, fmt.Errorf("uninstall directory changed: %s", childPath)
	}
	retained, err := c.cleanDirectory(parent, name, original, rest, inside)
	if err != nil || retained || ancestor {
		return true, err
	}
	return false, confined.RemoveSameDirChildNoFollow(dir, name, original)
}

func (c *uninstallCleanup) cleanDirectory(parent *os.Root, name string, original confined.FileMeta, rest string, kept []string) (bool, error) {
	child, err := parent.OpenRoot(name)
	if err != nil {
		return false, err
	}
	defer child.Close()
	dot, err := child.Open(".")
	if err != nil {
		return false, err
	}
	opened, err := confined.FileHandleMeta(dot)
	dot.Close()
	if err != nil {
		return false, err
	}
	if !opened.SameObject(original) {
		return false, fmt.Errorf("uninstall directory changed: %s", child.Name())
	}
	if rest != "" {
		return c.removeEntry(child, rest, kept)
	}
	entries, err := fs.ReadDir(child.FS(), ".")
	if err != nil {
		return false, err
	}
	keep := len(kept) != 0
	for _, entry := range entries {
		retained, err := c.removeEntry(child, entry.Name(), kept)
		if err != nil {
			return false, err
		}
		keep = keep || retained
	}
	return keep, nil
}

// RunBundleUninstall executes a bundle's uninstall steps and cleans up workspaces/app data.
// Returns 0 on success, 1 on failure or 2 for a partial removal.
func RunBundleUninstall(ctx context.Context, opts BundleUninstallOptions) (int, error) {
	stdout := opts.Stdout
	if stdout == nil {
		stdout = os.Stdout
	}
	LeaveAppImageEnvironment()
	if opts.AppDataName != "" || os.Getenv("WGSEXTRACT_GUI_APP_DATA_NAME") == "" {
		name := opts.AppDataName
		if name == "" {
			name = DefaultAppDataName
		}
		_ = os.Setenv("WGSEXTRACT_GUI_APP_DATA_NAME", name)
	}
	MigrateLegacyAppData()

	bundleAbs, err := filepath.Abs(opts.BundlePath)
	if err != nil {
		return 1, err
	}
	manifest, err := LoadManifestFromRootWithOptions(ctx, bundleAbs, nil)
	if err != nil {
		return 1, err
	}

	appData := AppSupportDirectory()
	workspacesDir := filepath.Join(appData, "BundleWorkspaces")
	bundleWorkspace := filepath.Join(workspacesDir, SafePathComponent(manifest.ID))
	usersWorkspace, err := ResolveUsersWorkspaceForUninstall(manifest, appData)
	if err != nil {
		return 1, err
	}

	var stepRoots []string
	for _, root := range []string{bundleWorkspace, usersWorkspace} {
		if root == "" {
			continue
		}
		dup := false
		for _, existing := range stepRoots {
			if existing == root {
				dup = true
				break
			}
		}
		if !dup && isManagedWorkspaceDir(root) {
			stepRoots = append(stepRoots, root)
		}
	}

	userFolders := collectUsersFoldersForUninstall(manifest, bundleWorkspace, usersWorkspace, appData)
	if opts.PrintWorkspace {
		for _, folder := range userFolders {
			fmt.Fprintln(stdout, folder)
		}
		return 0, nil
	}

	result := BundleUninstallResult{
		Status:  "ok",
		Results: []SetupCommandResult{},
		Log:     []string{},
	}
	note := func(line string) {
		fmt.Fprintln(stdout, line)
		result.Log = append(result.Log, line)
	}
	writeResult := func() error {
		rf := os.Getenv("WGSEXTRACT_GUI_UNINSTALL_RESULT_FILE")
		if rf == "" {
			return nil
		}
		encoded, merr := json.MarshalIndent(result, "", "  ")
		if merr != nil {
			return merr
		}
		return os.WriteFile(rf, append(encoded, '\n'), 0o600)
	}

	if len(stepRoots) == 0 {
		note(fmt.Sprintf("No workspace at %s; setup never ran, nothing to remove.", bundleWorkspace))
	}

	pm := NewProcessManager(ProcessManagerOptions{
		MaxOutputBytes: 1 << 20,
		MaxErrorBytes:  64 << 10,
	})
	var stepKept []string
	for _, root := range stepRoots {
		if result.Status != "ok" && result.Status != "partial" {
			break
		}
		// An unreadable manifest means this may not be a workspace the app made.
		if _, lerr := LoadManifestFromRootWithOptions(ctx, root, nil); lerr != nil {
			result.Status = "failed"
			result.Error = lerr.Error()
			break
		}
		effectiveUsers := usersWorkspace
		if effectiveUsers == "" {
			effectiveUsers = root
		}
		// The workspace can hold an earlier release's steps and scripts, which may
		// remove more than Setup created. Only the installed bundle's run, against
		// the workspace's files and records.
		summary, rerr := RunUninstall(ctx, manifest, root, pm, func(ev SetupEvent) {
			switch ev.Type {
			case "step-start":
				if ev.Step != nil {
					label := ev.Step.Label
					if label == "" {
						label = ev.Step.ID
					}
					fmt.Fprintf(stdout, "==> %s\n", label)
				}
			case "output":
				_, _ = io.WriteString(stdout, ev.Text)
			case "step-complete":
				if ev.StepResult != nil {
					code := "null"
					if ev.StepResult.ExitCode != nil {
						code = fmt.Sprintf("%d", *ev.StepResult.ExitCode)
					}
					fmt.Fprintf(stdout, "<== %s: %s (exit code %s)\n", ev.StepResult.ID, ev.StepResult.Status, code)
				}
			}
		}, SetupRunOptions{
			UsersWorkspace: effectiveUsers,
			AppDataDir:     appData,
			scriptRoot:     bundleAbs,
		})
		if rerr != nil {
			result.Status = "failed"
			result.Error = rerr.Error()
			break
		}
		result.Results = append(result.Results, summary.Results...)
		if summary.Status == "partial" {
			// A shared tool or personal file was kept. Don't sweep what the
			// script left in its runtime, or lose the bundle needed to retry it.
			result.Status = "partial"
			for _, dir := range []string{root, appData} {
				runtimeDir := filepath.Join(dir, "runtime", "wgsextract-cli")
				if _, err := os.Lstat(runtimeDir); !os.IsNotExist(err) {
					stepKept = append(stepKept, runtimeDir)
				}
			}
			if root == bundleWorkspace {
				for _, name := range []string{"manifest.json", workspaceSentinelFileName, "pages", "scripts"} {
					stepKept = append(stepKept, filepath.Join(root, name))
				}
				note(fmt.Sprintf("Kept %s for an uninstall retry.", filepath.Join(root, "manifest.json")))
			}
			result.Error = "Some files were kept by the uninstall steps."
		} else if summary.Status != "ok" {
			result.Status = summary.Status
			result.Error = summary.Error
		}
	}

	if result.Status != "ok" && result.Status != "partial" {
		allKept := append([]string{bundleWorkspace}, userFolders...)
		note(fmt.Sprintf("Uninstall steps failed; kept %s", strings.Join(allKept, ", ")))
		if err := writeResult(); err != nil {
			return 1, err
		}
		return 1, nil
	}

	// Stop before cleaning a parent of skipped data: a later pass could
	// otherwise remove its link or the settings needed to retry.
	remove := func(folder string, preserve []string) (int, error) {
		retained, err := removeExcept(folder, preserve)
		var reasons []string
		for _, item := range retained {
			message := fmt.Sprintf("Kept %s: %s", item.path, item.reason)
			note(message)
			reasons = append(reasons, message)
		}
		if err != nil {
			return 1, err
		}
		if len(retained) != 0 {
			result.Status = "partial"
			result.Error = strings.Join(reasons, "\n")
			if err := writeResult(); err != nil {
				return 1, err
			}
			return 2, nil
		}
		for _, path := range preserve {
			if isPathInsideDir(folder, path) {
				if isPathInsideDir(path, folder) {
					note(fmt.Sprintf("Kept %s: your workspace", folder))
				} else {
					note(fmt.Sprintf("Removed %s, except retained files and folders", folder))
				}
				return 0, nil
			}
		}
		note(fmt.Sprintf("Removed %s", folder))
		return 0, nil
	}

	var kept []string
	if !opts.RemoveWorkspace {
		for _, folder := range userFolders {
			if _, serr := os.Stat(folder); serr == nil {
				kept = append(kept, folder)
			}
		}
	} else {
		for _, folder := range userFolders {
			if code, err := remove(folder, stepKept); code != 0 {
				return code, err
			}
		}
	}

	cleanupKept := append(stepKept, kept...)
	if result.Status != "partial" && (isManagedWorkspaceDir(bundleWorkspace) || isRetainedWorkspaceDir(bundleWorkspace)) {
		for _, folder := range kept {
			if isPathInsideDir(bundleWorkspace, folder) {
				marker := filepath.Join(bundleWorkspace, workspaceSentinelFileName)
				if !isPathInsideDir(folder, bundleWorkspace) {
					// Steps succeeded. Keep resync ownership before cleanup removes the
					// manifest. A wholly retained workspace still has its manifest.
					if err := os.WriteFile(marker, []byte(retainedWorkspaceSentinelContents), 0o644); err != nil {
						return 1, err
					}
				}
				cleanupKept = append(cleanupKept, marker)
				break
			}
		}
	}

	if _, serr := os.Stat(bundleWorkspace); serr == nil {
		if code, err := remove(bundleWorkspace, cleanupKept); code != 0 {
			return code, err
		}
		if info, err := os.Lstat(workspacesDir); err == nil && info.IsDir() && info.Mode()&os.ModeIrregular == 0 {
			_ = os.Remove(workspacesDir)
		}
	}

	if opts.RemoveAppData {
		if _, serr := os.Stat(appData); serr == nil {
			if code, err := remove(appData, cleanupKept); code != 0 {
				return code, err
			}
		}
	}

	if err := writeResult(); err != nil {
		return 1, err
	}
	if result.Status == "partial" {
		return 2, nil
	}
	return 0, nil
}

// ParseUninstallArgs parses `wgsextractd uninstall-bundle` flags in any order.
func ParseUninstallArgs(argv []string) (BundleUninstallOptions, error) {
	const usage = "Usage: wgsextractd uninstall-bundle [--app-data-name <name>] [--print-workspace] [--remove-workspace] [--remove-app-data] <bundle>"
	var opts BundleUninstallOptions
	var positional []string
	for i := 0; i < len(argv); i++ {
		arg := argv[i]
		switch arg {
		case "--app-data-name":
			if i+1 >= len(argv) || argv[i+1] == "" {
				return opts, errors.New(usage)
			}
			i++
			opts.AppDataName = argv[i]
		case "--print-workspace":
			opts.PrintWorkspace = true
		case "--remove-workspace":
			opts.RemoveWorkspace = true
		case "--remove-app-data":
			opts.RemoveAppData = true
		default:
			if strings.HasPrefix(arg, "--") {
				return opts, errors.New(usage)
			}
			positional = append(positional, arg)
		}
	}
	if len(positional) != 1 {
		return opts, errors.New(usage)
	}
	opts.BundlePath = positional[0]
	return opts, nil
}
