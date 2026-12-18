package runner

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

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

// BundleUninstallOptions configures RunBundleUninstall (matching bundle-uninstall-cli.ts).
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
	_, legacyStatErr := os.Stat(legacy)
	_, settingsStatErr := os.Stat(legacySettings)
	if legacyStatErr != nil && settingsStatErr != nil {
		return
	}
	appData := AppSupportDirectory()
	destSettings := filepath.Join(appData, "settings.json")
	if settingsStatErr == nil {
		if _, err := os.Stat(destSettings); os.IsNotExist(err) {
			if err := os.MkdirAll(appData, 0o755); err == nil {
				if data, rerr := os.ReadFile(legacySettings); rerr == nil {
					_ = os.WriteFile(destSettings, data, 0o600)
				}
			}
		}
	}
	settingsText := ""
	if settingsStatErr == nil {
		if raw, err := os.ReadFile(legacySettings); err == nil {
			settingsText = string(raw)
		}
	}
	encodedLegacy, _ := json.Marshal(legacy)
	legacyNeedle := strings.Trim(string(encodedLegacy), `"`)
	pointedInto := legacyNeedle != "" && strings.Contains(settingsText, legacyNeedle)
	_, hasWorkspacesErr := os.Stat(filepath.Join(legacy, "BundleWorkspaces"))
	if !pointedInto && hasWorkspacesErr != nil {
		_ = os.RemoveAll(legacy)
	}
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

func removeExcept(directory string, kept []string) error {
	var inside []string
	for _, root := range kept {
		if isPathInsideDir(directory, root) {
			inside = append(inside, root)
		}
	}
	if len(inside) == 0 {
		return os.RemoveAll(directory)
	}
	for _, root := range inside {
		if rel, err := filepath.Rel(directory, root); err == nil && rel == "." {
			return nil
		}
	}
	entries, err := os.ReadDir(directory)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	for _, entry := range entries {
		if err := removeExcept(filepath.Join(directory, entry.Name()), inside); err != nil {
			return err
		}
	}
	return nil
}

// RunBundleUninstall executes a bundle's uninstall steps and cleans up workspaces/app data,
// matching gui/app/web/src/server/bundle-uninstall-cli.ts. Returns exit code (0 or 1).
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
	for _, root := range stepRoots {
		if result.Status != "ok" {
			break
		}
		wsManifest, lerr := LoadManifestFromRootWithOptions(ctx, root, nil)
		if lerr != nil {
			result.Status = "failed"
			result.Error = lerr.Error()
			break
		}
		effectiveUsers := usersWorkspace
		if effectiveUsers == "" {
			effectiveUsers = root
		}
		summary, rerr := RunUninstall(ctx, wsManifest, root, pm, func(ev SetupEvent) {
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
		})
		if rerr != nil {
			result.Status = "failed"
			result.Error = rerr.Error()
			break
		}
		result.Status = summary.Status
		result.Results = summary.Results
		result.Error = summary.Error
	}

	if result.Status != "ok" {
		allKept := append([]string{bundleWorkspace}, userFolders...)
		note(fmt.Sprintf("Uninstall steps failed; kept %s", strings.Join(allKept, ", ")))
		if err := writeResult(); err != nil {
			return 1, err
		}
		return 1, nil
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
			if err := os.RemoveAll(folder); err != nil {
				return 1, err
			}
			note(fmt.Sprintf("Removed %s", folder))
		}
	}

	cleanupKept := append([]string(nil), kept...)
	if isManagedWorkspaceDir(bundleWorkspace) || isRetainedWorkspaceDir(bundleWorkspace) {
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
		if err := removeExcept(bundleWorkspace, cleanupKept); err != nil {
			return 1, err
		}
		keptInside := false
		for _, f := range kept {
			if isPathInsideDir(bundleWorkspace, f) {
				keptInside = true
				break
			}
		}
		if keptInside {
			note(fmt.Sprintf("Removed %s, except your folders in it", bundleWorkspace))
		} else {
			note(fmt.Sprintf("Removed %s", bundleWorkspace))
		}
		_ = os.Remove(workspacesDir)
	}

	if opts.RemoveAppData {
		if _, serr := os.Stat(appData); serr == nil {
			if err := removeExcept(appData, cleanupKept); err != nil {
				return 1, err
			}
			keptInside := false
			for _, f := range kept {
				if isPathInsideDir(appData, f) {
					keptInside = true
					break
				}
			}
			if keptInside {
				note(fmt.Sprintf("Removed %s, except your folders in it", appData))
			} else {
				note(fmt.Sprintf("Removed %s", appData))
			}
		}
	}

	if err := writeResult(); err != nil {
		return 1, err
	}
	return 0, nil
}

// ParseUninstallArgs parses bundle-uninstall-cli.ts style flags in any order.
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
