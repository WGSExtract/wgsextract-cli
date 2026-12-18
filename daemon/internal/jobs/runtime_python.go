package jobs

import (
	"encoding/json"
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
func ResolveInstalledRuntimeRoot(appSupportDir string) (executable string, appDir string, extraEnv []string) {
	appDir = strings.TrimSpace(os.Getenv("WGSEXTRACT_APP_DIR"))
	if appDir == "" && strings.TrimSpace(appSupportDir) != "" {
		appDir = filepath.Join(appSupportDir, "runtime", "wgsextract-cli", "app")
	}
	if appDir == "" {
		return "", "", nil
	}

	pythonRel := filepath.Join("bin", "python")
	if runtime.GOOS == "windows" {
		pythonRel = "python.exe"
	}

	activationPath := filepath.Join(appDir, ".pixi", "wgsextract-activation.json")
	if raw, err := os.ReadFile(activationPath); err == nil {
		var doc pixiActivationDocument
		if json.Unmarshal(raw, &doc) == nil && strings.TrimSpace(doc.Prefix) != "" {
			candidate := filepath.Join(doc.Prefix, pythonRel)
			if info, serr := os.Stat(candidate); serr == nil && !info.IsDir() {
				env := buildActivationEnv(doc, installedRuntimeCacheEnv(appSupportDir))
				return candidate, filepath.Clean(appDir), bundledPixiEnv(appDir, env)
			}
		}
	}

	candidate := filepath.Join(appDir, ".pixi", "envs", "default", pythonRel)
	if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
		return candidate, filepath.Clean(appDir), bundledPixiEnv(appDir, installedRuntimeCacheEnv(appSupportDir))
	}
	return "", "", nil
}

// ResolveInstalledRuntimePython resolves the desktop app's installed WGS Extract CLI
// Python interpreter (from WGSEXTRACT_APP_DIR or <appSupportDir>/runtime/wgsextract-cli/app),
// honoring Pixi's wgsextract-activation.json (including Windows detached environments)
// when present. Returns empty executable when no installed runtime is found yet.
func ResolveInstalledRuntimePython(appSupportDir string) (executable string, extraEnv []string) {
	executable, _, extraEnv = ResolveInstalledRuntimeRoot(appSupportDir)
	return executable, extraEnv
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
