package jobs

import (
	"encoding/json"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

type pixiActivationDocument struct {
	Prefix    string            `json:"prefix"`
	Path      []string          `json:"path"`
	Variables map[string]string `json:"variables"`
}

// ResolveInstalledRuntimeRoot resolves the desktop app's installed WGS Extract CLI
// Python interpreter AND its owning app directory (from WGSEXTRACT_APP_DIR or
// <appSupportDir>/runtime/wgsextract-cli/app), honoring Pixi's wgsextract-activation.json
// (including detached Pixi environments whose Prefix lives outside appDir).
// A stale managed activation returns a setup_required RequestError; an absent
// runtime returns empty paths without an error, preserving caller fallbacks.
func ResolveInstalledRuntimeRoot(appSupportDir string) (executable string, appDir string, extraEnv []string, err error) {
	appDir = strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR"))
	if appDir == "" && strings.TrimSpace(appSupportDir) != "" {
		appDir = filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
	}
	if appDir == "" {
		return "", "", nil, nil
	}

	pythonRel := filepath.Join("bin", "python")
	if runtime.GOOS == "windows" {
		pythonRel = "python.exe"
	}

	activationPath := filepath.Join(appDir, ".pixi", "wgsextract-activation.json")
	if raw, err := os.ReadFile(activationPath); err == nil {
		var doc pixiActivationDocument
		if json.Unmarshal(raw, &doc) == nil && strings.TrimSpace(doc.Prefix) != "" {
			// Setup is the only activation capture point. Resolution is also used
			// by startup and previews, so leave the record intact and ask for Setup.
			if staleManagedActivation(appDir, doc.Prefix) {
				return "", "", nil, &RequestError{Status: http.StatusServiceUnavailable, Code: "setup_required", Message: "Run Setup again to repair the saved WGS Extract environment."}
			}
			candidate := filepath.Join(doc.Prefix, pythonRel)
			if info, serr := os.Stat(candidate); serr == nil && !info.IsDir() {
				env := buildActivationEnv(doc, installedRuntimeCacheEnv(appSupportDir))
				return candidate, filepath.Clean(appDir), bundledPixiEnv(appDir, env), nil
			}
		}
	}

	candidate := filepath.Join(appDir, ".pixi", "envs", "default", pythonRel)
	if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
		return candidate, filepath.Clean(appDir), bundledPixiEnv(appDir, installedRuntimeCacheEnv(appSupportDir)), nil
	}
	return "", "", nil, nil
}

// ResolveInstalledRuntimePython resolves the desktop app's installed WGS Extract CLI
// Python interpreter (from WGSEXTRACT_APP_DIR or <appSupportDir>/runtime/wgsextract-cli/app),
// honoring Pixi's wgsextract-activation.json (including Windows detached environments)
// when present. Returns empty executable when no installed runtime is found yet.
func ResolveInstalledRuntimePython(appSupportDir string) (executable string, extraEnv []string, err error) {
	executable, _, extraEnv, err = ResolveInstalledRuntimeRoot(appSupportDir)
	return executable, extraEnv, err
}

// Native Python launches bypass the shell wrapper's per-run cache default.
// Apply it before activation, which may explicitly override it with an empty value.
func installedRuntimeCacheEnv(appSupportDir string) []string {
	env := scrubBridgeEnv(nil)
	isCacheKey := func(key string) bool {
		return key == "PIXI_CACHE_DIR" || (runtime.GOOS == "windows" && strings.EqualFold(key, "PIXI_CACHE_DIR"))
	}
	for _, entry := range env {
		key, value, _ := strings.Cut(entry, "=")
		if isCacheKey(key) && value != "" {
			return env
		}
	}
	var cacheDir string
	if runtime.GOOS == "windows" {
		base := os.Getenv("WGSEXTRACT_PIXI_BASE_DIR")
		if base == "" {
			local := os.Getenv("LOCALAPPDATA")
			if local == "" {
				return env
			}
			base = filepath.Join(local, "WGSExtractPixi")
		}
		cacheDir = filepath.Join(base, "cache")
	} else {
		if strings.TrimSpace(appSupportDir) == "" {
			return env
		}
		// WGSEXTRACT_APP_DIR changes the selected app, not the managed cache root.
		cacheDir = filepath.Join(appSupportDir, "runtime", "wgsextract-cli", ".pixi", "cache")
	}
	out := make([]string, 0, len(env)+1)
	for _, entry := range env {
		key, _, _ := strings.Cut(entry, "=")
		if !isCacheKey(key) {
			out = append(out, entry)
		}
	}
	return append(out, "PIXI_CACHE_DIR="+cacheDir)
}

// Native jobs bypass the shell wrapper, so they must also keep bundled Pixi's
// state inside the removable runtime rather than creating ~/.pixi/bin and envs.
func bundledPixiEnv(appDir string, env []string) []string {
	home := filepath.Join(filepath.Dir(appDir), ".pixi")
	name := "pixi"
	if runtime.GOOS == "windows" {
		name = "pixi.exe"
	}
	if info, err := os.Stat(filepath.Join(home, "bin", name)); err != nil || info.IsDir() {
		return env
	}
	if env == nil {
		env = scrubBridgeEnv(nil)
	}
	out := make([]string, 0, len(env)+1)
	for _, entry := range env {
		key, _, _ := strings.Cut(entry, "=")
		if key == "PIXI_HOME" || (runtime.GOOS == "windows" && strings.EqualFold(key, "PIXI_HOME")) {
			continue
		}
		out = append(out, entry)
	}
	return append(out, "PIXI_HOME="+home)
}

func buildActivationEnv(doc pixiActivationDocument, base []string) []string {
	base = scrubBridgeEnv(base)
	var validPath []string
	for _, entry := range doc.Path {
		if entry != "" && !strings.ContainsRune(entry, '\x00') {
			validPath = append(validPath, entry)
		}
	}

	overrides := make(map[string]string, len(doc.Variables))
	for k, v := range doc.Variables {
		if k == "" || strings.ContainsAny(k, "=\x00") || strings.ContainsRune(v, '\x00') {
			continue
		}
		if strings.HasPrefix(strings.ToUpper(k), "GFC_") {
			continue
		}
		overrides[k] = v
	}

	out := make([]string, 0, len(base)+len(overrides)+1)
	seen := make(map[string]bool, len(overrides))
	pathWritten := false
	normKey := func(k string) string {
		if runtime.GOOS == "windows" {
			return strings.ToUpper(k)
		}
		return k
	}
	normOverrides := make(map[string]string, len(overrides))
	origOverrideKey := make(map[string]string, len(overrides))
	for k, v := range overrides {
		nk := normKey(k)
		normOverrides[nk] = v
		origOverrideKey[nk] = k
	}

	for _, kv := range base {
		k, v, ok := strings.Cut(kv, "=")
		if !ok {
			continue
		}
		nk := normKey(k)
		if nk == "PATH" && len(validPath) > 0 {
			joined := strings.Join(validPath, string(os.PathListSeparator))
			if v != "" {
				joined += string(os.PathListSeparator) + v
			}
			out = append(out, k+"="+joined)
			pathWritten = true
			continue
		}
		if ov, exists := normOverrides[nk]; exists {
			out = append(out, origOverrideKey[nk]+"="+ov)
			seen[nk] = true
			continue
		}
		out = append(out, kv)
	}
	if !pathWritten && len(validPath) > 0 {
		out = append(out, "PATH="+strings.Join(validPath, string(os.PathListSeparator)))
	}
	for nk, v := range normOverrides {
		if !seen[nk] {
			out = append(out, origOverrideKey[nk]+"="+v)
		}
	}
	return out
}

// Explicit runtime overrides and developer checkouts are not managed installs.
func staleManagedActivation(appDir, prefix string) bool {
	if strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR")) != "" {
		return false
	}
	if _, err := os.Stat(filepath.Join(appDir, ".git")); err == nil {
		return false
	}
	envs := filepath.Join(appDir, ".pixi", "envs")
	if sameRuntimePath(prefix, filepath.Join(envs, "default")) {
		return false
	}
	resolved, err := filepath.EvalSymlinks(prefix)
	if err != nil {
		return false
	}
	if sameRuntimePath(filepath.Dir(resolved), envs) {
		return true
	}
	// Detached environments record their owning manifest. Their location alone
	// (or a saved shell variable) cannot distinguish another checkout's prefix.
	raw, err := os.ReadFile(filepath.Join(prefix, "conda-meta", "pixi"))
	if err != nil {
		return false
	}
	var record struct {
		Manifest    string `json:"manifest_path"`
		Environment string `json:"environment_name"`
	}
	return json.Unmarshal(raw, &record) == nil && record.Environment != "" &&
		record.Environment != "default" && sameRuntimePath(record.Manifest, filepath.Join(appDir, "pixi.toml"))
}

func sameRuntimePath(a, b string) bool {
	return confined.SamePathObject(a, b)
}
