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
				return candidate, filepath.Clean(appDir), buildActivationEnv(doc)
			}
		}
	}

	candidate := filepath.Join(appDir, ".pixi", "envs", "default", pythonRel)
	if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
		return candidate, filepath.Clean(appDir), nil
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

func buildActivationEnv(doc pixiActivationDocument) []string {
	base := scrubBridgeEnv(nil)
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
