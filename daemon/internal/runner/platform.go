package runner

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
)

const (
	bundleWorkspaceToken = "{{bundleWorkspace}}"
	usersWorkspaceToken  = "{{usersWorkspace}}"
)

var (
	envVarPattern = regexp.MustCompile(`\$\{([A-Za-z_][A-Za-z0-9_]*)\}`)
	platformDirs  = map[string]struct{}{
		"windows": {},
		"posix":   {},
		"macos":   {},
		"linux":   {},
	}
	windowsScriptExts = []string{".ps1", ".cmd", ".bat", ".py"}
	posixScriptExts   = []string{".sh", ".py"}
)

// ResolvedCommand is the OS-native executable and argument vector to spawn.
type ResolvedCommand struct {
	Executable string
	Args       []string
}

// PlatformCommand translates script and Unix-helper references into OS-native invocations.
func PlatformCommand(executable string, args []string) (ResolvedCommand, error) {
	return platformCommandForOS(executable, args, runtime.GOOS)
}

// ResolvePlatformCommand checks bare runtime names only when preparing to launch.
func ResolvePlatformCommand(ctx context.Context, executable string, args []string) (ResolvedCommand, error) {
	resolved, err := PlatformCommand(executable, args)
	if err != nil {
		return resolved, err
	}
	var names []string
	switch strings.ToLower(resolved.Executable) {
	case "python", "python.exe":
		names = []string{"python", "python3"}
	case "python3", "python3.exe":
		names = []string{"python3", "python"}
	case "powershell", "powershell.exe":
		names = []string{"powershell.exe", "pwsh"}
	case "pwsh", "pwsh.exe":
		names = []string{"pwsh", "powershell.exe"}
	}
	if len(names) != 0 {
		// An explicit suffix or spelling may identify a different executable on POSIX.
		if names[0] != resolved.Executable {
			names = append([]string{resolved.Executable}, names...)
		}
		resolved.Executable, err = FindRuntime(ctx, names...)
	}
	return resolved, err
}

func platformCommandForOS(executable string, args []string, goos string) (ResolvedCommand, error) {
	if goos != "windows" {
		ext := strings.ToLower(filepath.Ext(executable))
		switch ext {
		case ".sh":
			out := make([]string, 0, len(args)+1)
			out = append(out, executable)
			out = append(out, args...)
			return ResolvedCommand{Executable: "/bin/sh", Args: out}, nil
		case ".py":
			out := make([]string, 0, len(args)+1)
			out = append(out, executable)
			out = append(out, args...)
			return ResolvedCommand{Executable: "python3", Args: out}, nil
		default:
			cp := make([]string, len(args))
			copy(cp, args)
			return ResolvedCommand{Executable: executable, Args: cp}, nil
		}
	}

	if executable == "/usr/bin/env" {
		if len(args) == 0 || args[0] == "" {
			return ResolvedCommand{}, errors.New("Missing tool for /usr/bin/env.")
		}
		tool := args[0]
		rest := args[1:]
		if tool == "which" {
			if len(rest) > 0 && isPathLike(rest[0]) {
				return windowsPathExistsCommand(rest[0]), nil
			}
			cp := make([]string, len(rest))
			copy(cp, rest)
			return ResolvedCommand{Executable: "where.exe", Args: cp}, nil
		}
		cp := make([]string, len(rest))
		copy(cp, rest)
		return ResolvedCommand{Executable: tool, Args: cp}, nil
	}
	if executable == "/bin/sh" {
		if len(args) == 0 || args[0] == "" {
			return ResolvedCommand{}, errors.New("Missing script for /bin/sh.")
		}
		return windowsScriptCommand(args[0], args[1:]), nil
	}
	return windowsScriptCommand(executable, args), nil
}

func windowsScriptCommand(executable string, args []string) ResolvedCommand {
	ext := strings.ToLower(filepath.Ext(executable))
	if ext == ".sh" {
		ps1 := executable[:len(executable)-3] + ".ps1"
		if _, err := os.Stat(ps1); err == nil {
			return powershellCommand(ps1, args)
		}
	}
	if ext == ".ps1" {
		return powershellCommand(executable, args)
	}
	if ext == ".py" {
		out := make([]string, 0, len(args)+1)
		out = append(out, executable)
		out = append(out, args...)
		return ResolvedCommand{Executable: "python", Args: out}
	}
	cp := make([]string, len(args))
	copy(cp, args)
	return ResolvedCommand{Executable: executable, Args: cp}
}

func powershellCommand(script string, args []string) ResolvedCommand {
	out := make([]string, 0, len(args)+6)
	out = append(out, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script)
	out = append(out, args...)
	return ResolvedCommand{Executable: "powershell.exe", Args: out}
}

func windowsPathExistsCommand(candidate string) ResolvedCommand {
	quoted := "'" + strings.ReplaceAll(candidate, "'", "''") + "'"
	script := strings.Join([]string{
		"$candidate = " + quoted,
		"$extensions = @('', '.exe', '.cmd', '.ps1')",
		"foreach ($extension in $extensions) {",
		"  $probe = [string]::Concat($candidate, $extension)",
		"  if (Test-Path -LiteralPath $probe -PathType Leaf) { Write-Output $probe; exit 0 }",
		"}",
		"exit 1",
	}, "; ")
	return ResolvedCommand{
		Executable: "powershell.exe",
		Args:       []string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script},
	}
}

func isPathLike(v string) bool {
	return filepath.IsAbs(v) || strings.ContainsAny(v, `/\`)
}

// CurrentSetupPlatform returns the Classic manifest platform token for runtime.GOOS.
func CurrentSetupPlatform() string {
	return SetupPlatformForOS(runtime.GOOS)
}

// SetupPlatformForOS maps a Go GOOS value to the manifest platform identifier.
func SetupPlatformForOS(goos string) string {
	switch goos {
	case "darwin":
		return "macos"
	case "windows":
		return "windows"
	default:
		return "linux"
	}
}

// ApplicationSupportDirectory returns the OS-conventional app support directory.
func ApplicationSupportDirectory() string {
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, "Library", "Application Support")
	case "windows":
		if local := os.Getenv("LOCALAPPDATA"); local != "" {
			return local
		}
		return filepath.Join(home, "AppData", "Local")
	default:
		if xdg := os.Getenv("XDG_DATA_HOME"); xdg != "" {
			return xdg
		}
		return filepath.Join(home, ".local", "share")
	}
}

// AppSupportDirectory returns the app's data folder inside ApplicationSupportDirectory.
func AppSupportDirectory() string {
	name := strings.TrimSpace(os.Getenv("WGSEXTRACT_GUI_APP_DATA_NAME"))
	if name == "" {
		name = "WGSExtract-gui-dev"
	}
	return filepath.Join(ApplicationSupportDirectory(), SafePathComponent(name))
}

// SafePathComponent sanitizes a single path component.
func SafePathComponent(value string) string {
	var b strings.Builder
	b.Grow(len(value))
	for i := 0; i < len(value); i++ {
		c := value[i]
		if (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-' {
			b.WriteByte(c)
		} else {
			b.WriteByte('-')
		}
	}
	sanitized := strings.Trim(b.String(), ".-")
	if sanitized == "" {
		return "bundle"
	}
	return sanitized
}

// EnvironmentKey converts a field/config ID into an uppercase env-safe suffix.
func EnvironmentKey(value string) string {
	var b strings.Builder
	b.Grow(len(value))
	for i := 0; i < len(value); i++ {
		c := value[i]
		switch {
		case c >= 'A' && c <= 'Z', c >= '0' && c <= '9':
			b.WriteByte(c)
		case c >= 'a' && c <= 'z':
			b.WriteByte(c - ('a' - 'A'))
		default:
			b.WriteByte('_')
		}
	}
	return b.String()
}

// BundleEnvironment returns the standard WGSEXTRACT_GUI_* variables exported to bundle scripts.
func BundleEnvironment(bundleRoot, usersWorkspace, appDataDir string) map[string]string {
	if usersWorkspace == "" {
		usersWorkspace = bundleRoot
	}
	if appDataDir == "" {
		appDataDir = AppSupportDirectory()
	}
	return map[string]string{
		"WGSEXTRACT_GUI_BUNDLE_ROOT":      bundleRoot,
		"WGSEXTRACT_GUI_BUNDLE_WORKSPACE": bundleRoot,
		"WGSEXTRACT_GUI_USERS_WORKSPACE":  usersWorkspace,
		"WGSEXTRACT_GUI_APP_DATA":         appDataDir,
	}
}

// MergeEnvironment builds an exec.Cmd Env slice from baseEnv (defaults to os.Environ()) overlaid with overrides.
func MergeEnvironment(baseEnv []string, overrides ...map[string]string) []string {
	if baseEnv == nil {
		baseEnv = os.Environ()
	}
	order := make([]string, 0, len(baseEnv))
	values := make(map[string]string, len(baseEnv))
	keyCase := make(map[string]string, len(baseEnv))
	norm := func(k string) string {
		if runtime.GOOS == "windows" {
			return strings.ToUpper(k)
		}
		return k
	}
	set := func(k, v string) {
		nk := norm(k)
		if existing, ok := keyCase[nk]; ok {
			values[existing] = v
			return
		}
		keyCase[nk] = k
		order = append(order, k)
		values[k] = v
	}
	for _, entry := range baseEnv {
		k, v, ok := strings.Cut(entry, "=")
		if !ok {
			continue
		}
		set(k, v)
	}
	for _, m := range overrides {
		for k, v := range m {
			set(k, v)
		}
	}
	out := make([]string, 0, len(order))
	for _, k := range order {
		out = append(out, k+"="+values[k])
	}
	return out
}

// ExpandPathTokens expands Classic bundle path placeholders and leading ~.
func ExpandPathTokens(value, bundleRoot, usersWorkspace, appDataDir, configPathValue string) string {
	home, _ := os.UserHomeDir()
	configHome := os.Getenv("XDG_CONFIG_HOME")
	if configHome == "" {
		configHome = filepath.Join(home, ".config")
	}
	appSupport := ApplicationSupportDirectory()
	if usersWorkspace == "" {
		usersWorkspace = bundleRoot
	}
	if appDataDir == "" {
		appDataDir = AppSupportDirectory()
	}
	configDir := ""
	if configPathValue != "" {
		configDir = filepath.Dir(configPathValue)
	}
	fileURL := (&url.URL{Scheme: "file", Path: filepath.ToSlash(bundleRoot)}).String()

	expanded := value
	expanded = replacePathToken(expanded, "{{bundleRoot}}", bundleRoot)
	expanded = replacePathToken(expanded, bundleWorkspaceToken, bundleRoot)
	expanded = replacePathToken(expanded, usersWorkspaceToken, usersWorkspace)
	expanded = strings.ReplaceAll(expanded, "{{bundleWorkspaceFileURL}}", fileURL)
	expanded = strings.ReplaceAll(expanded, "{{bundleRootBasename}}", filepath.Base(bundleRoot))
	expanded = replacePathToken(expanded, "{{home}}", home)
	expanded = replacePathToken(expanded, "{{configHome}}", configHome)
	expanded = replacePathToken(expanded, "{{userConfig}}", configHome)
	expanded = replacePathToken(expanded, "{{applicationSupport}}", appSupport)
	expanded = replacePathToken(expanded, "{{appConfig}}", appSupport)
	expanded = replacePathToken(expanded, "{{appData}}", appDataDir)
	expanded = strings.ReplaceAll(expanded, "{{configPath}}", configPathValue)
	expanded = replacePathToken(expanded, "{{configDir}}", configDir)

	expanded = expandHomePrefix(expanded, home)

	expanded = envVarPattern.ReplaceAllStringFunc(expanded, func(match string) string {
		key := match[2 : len(match)-1]
		if val, ok := os.LookupEnv(key); ok {
			return val
		}
		return match
	})
	return expanded
}

func expandHomePrefix(path, home string) string {
	if home == "" {
		return path
	}
	if path == "~" {
		return home
	}
	if strings.HasPrefix(path, "~/") || (runtime.GOOS == "windows" && strings.HasPrefix(path, `~\`)) {
		return filepath.Join(home, path[2:])
	}
	return path
}

func replacePathToken(value, token, replacement string) string {
	if !strings.Contains(value, token) {
		return value
	}
	sep := string(filepath.Separator)
	withTrailing := replacement
	if withTrailing != "" && !strings.HasSuffix(withTrailing, "/") && !strings.HasSuffix(withTrailing, `\`) {
		withTrailing += sep
	}
	out := strings.ReplaceAll(value, token+"/", withTrailing)
	out = strings.ReplaceAll(out, token+`\`, withTrailing)
	out = strings.ReplaceAll(out, token, replacement)
	if filepath.Separator == '\\' {
		out = strings.ReplaceAll(out, "/", `\`)
	}
	return out
}

// ResolveUserPath expands tokens and resolves relative paths against bundleRoot.
func ResolveUserPath(value, bundleRoot string) string {
	expanded := ExpandPathTokens(value, bundleRoot, "", "", "")
	if filepath.IsAbs(expanded) {
		return filepath.Clean(expanded)
	}
	return filepath.Join(bundleRoot, expanded)
}

// ResolveBundlePath ensures value resolves strictly inside bundleRoot (rejecting absolute paths,
// ".." escapes, and symlink escapes).
func ResolveBundlePath(value, bundleRoot string) (string, error) {
	expanded := ExpandPathTokens(value, bundleRoot, "", "", "")
	return ResolvePathWithinRoot(expanded, bundleRoot, value)
}

// ResolvePathWithinRoot verifies that value is relative and resolves inside root (including symlink resolution).
func ResolvePathWithinRoot(value, root, originalValue string) (string, error) {
	if originalValue == "" {
		originalValue = value
	}
	if filepath.IsAbs(value) {
		return "", fmt.Errorf("Bundle script paths must be relative: %s", originalValue)
	}
	absRoot, err := filepath.Abs(root)
	if err != nil {
		return "", err
	}
	candidate := filepath.Clean(filepath.Join(absRoot, value))
	if !isPathInside(candidate, absRoot) {
		return "", fmt.Errorf("Bundle script path escapes bundle root: %s", originalValue)
	}
	if realCandidate, err := filepath.EvalSymlinks(candidate); err == nil {
		realRoot, rerr := filepath.EvalSymlinks(absRoot)
		if rerr != nil {
			realRoot = absRoot
		}
		if !isPathInside(realCandidate, realRoot) {
			return "", fmt.Errorf("Bundle script path escapes bundle root: %s", originalValue)
		}
		return realCandidate, nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	return candidate, nil
}

func isPathInside(candidate, root string) bool {
	rel, err := filepath.Rel(root, candidate)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

// IsPlatformScriptReference reports whether scriptPath points under bundleRoot's scripts/ tree.
func IsPlatformScriptReference(scriptPath, bundleRoot string) bool {
	rel := relativeToBundleRoot(scriptPath, bundleRoot)
	return isBundleScriptPath(normalizeScriptRelPath(rel))
}

// ResolvePlatformScriptPath resolves a bundle script reference to the best platform-specific candidate
// inside bundleRoot/scripts/.
func ResolvePlatformScriptPath(scriptPath, bundleRoot string) (string, error) {
	rel := normalizeScriptRelPath(relativeToBundleRoot(scriptPath, bundleRoot))
	fallback, err := ResolveBundlePath(rel, bundleRoot)
	if err != nil {
		return "", err
	}
	if !isBundleScriptPath(rel) {
		return fallback, nil
	}
	for _, candidate := range platformScriptCandidates(rel) {
		safe, cerr := ResolveBundlePath(candidate, bundleRoot)
		if cerr != nil {
			continue
		}
		if info, serr := os.Stat(safe); serr == nil && !info.IsDir() {
			return safe, nil
		}
	}
	return fallback, nil
}

func relativeToBundleRoot(scriptPath, bundleRoot string) string {
	if bundleRoot == "" || !filepath.IsAbs(scriptPath) {
		return scriptPath
	}
	absRoot, err := filepath.Abs(bundleRoot)
	if err != nil {
		return scriptPath
	}
	absScript, err := filepath.Abs(scriptPath)
	if err != nil {
		return scriptPath
	}
	if !isPathInside(absScript, absRoot) {
		return scriptPath
	}
	rel, err := filepath.Rel(absRoot, absScript)
	if err != nil {
		return scriptPath
	}
	return rel
}

func normalizeScriptRelPath(v string) string {
	s := strings.ReplaceAll(strings.TrimSpace(v), `\`, "/")
	for strings.HasPrefix(s, "./") {
		s = s[2:]
	}
	return s
}

func isBundleScriptPath(norm string) bool {
	if !strings.HasPrefix(norm, "scripts/") || strings.HasPrefix(norm, "/") {
		return false
	}
	for _, seg := range strings.Split(norm, "/") {
		if seg == ".." {
			return false
		}
	}
	return true
}

func platformScriptCandidates(scriptPath string) []string {
	parts := strings.Split(scriptPath, "/")
	scriptsIdx := -1
	for i, p := range parts {
		if p == "scripts" {
			scriptsIdx = i
			break
		}
	}
	if scriptsIdx < 0 || len(parts) < 2 {
		return []string{scriptPath}
	}
	fileName := parts[len(parts)-1]
	next := ""
	if scriptsIdx+1 < len(parts) {
		next = parts[scriptsIdx+1]
	}
	hasPlatDir := false
	if next == "linux" {
		hasPlatDir = len(parts) > scriptsIdx+3
	} else if _, ok := platformDirs[next]; ok {
		hasPlatDir = true
	}
	var logicalDir string
	if hasPlatDir {
		logicalDir = strings.Join(parts[:scriptsIdx+1], "/")
	} else {
		logicalDir = strings.Join(parts[:len(parts)-1], "/")
	}

	stem := scriptStem(fileName)
	exts := platformExtensionsFor(fileName)
	dirs := platformScriptDirectories(logicalDir)

	out := make([]string, 0, len(dirs)*len(exts)+1)
	for _, dir := range dirs {
		for _, ext := range exts {
			out = append(out, path.Join(dir, stem+ext))
		}
	}
	out = append(out, scriptPath)
	return out
}

func platformScriptDirectories(logicalDir string) []string {
	switch runtime.GOOS {
	case "windows":
		return []string{path.Join(logicalDir, "windows"), path.Join(logicalDir, "posix")}
	case "darwin":
		return []string{path.Join(logicalDir, "macos"), path.Join(logicalDir, "posix")}
	case "linux":
		var dirs []string
		if distro := readLinuxDistroID(); distro != "" {
			dirs = append(dirs, path.Join(logicalDir, "linux", distro))
		}
		dirs = append(dirs, path.Join(logicalDir, "linux"), path.Join(logicalDir, "posix"))
		return dirs
	default:
		return []string{path.Join(logicalDir, "posix")}
	}
}

func readLinuxDistroID() string {
	data, err := os.ReadFile("/etc/os-release")
	if err != nil {
		return ""
	}
	for _, line := range strings.Split(string(data), "\n") {
		if strings.HasPrefix(line, "ID=") {
			val := strings.Trim(strings.TrimSpace(strings.TrimPrefix(line, "ID=")), `"'`)
			val = strings.ToLower(val)
			if val != "" && !strings.ContainsAny(val, `/\.`) {
				return val
			}
		}
	}
	return ""
}

func platformExtensionsFor(fileName string) []string {
	ext := strings.ToLower(path.Ext(fileName))
	if runtime.GOOS == "windows" {
		if ext == ".py" {
			return []string{".py", ".ps1", ".cmd", ".bat"}
		}
		return windowsScriptExts
	}
	if ext == ".py" {
		return []string{".py", ".sh"}
	}
	return posixScriptExts
}

func scriptStem(fileName string) string {
	ext := path.Ext(fileName)
	if ext == "" {
		return fileName
	}
	return strings.TrimSuffix(fileName, ext)
}
