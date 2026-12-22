package runner

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type runtimeProbeKey struct {
	path        string
	size        int64
	modified    int64
	args        string
	environment string
}
type runtimeProbeResult struct {
	ok      bool
	expires time.Time
}

var runtimeProbes sync.Map

// FindRuntime selects a runtime that completes a bounded startup check, not just
// a PATH entry (Windows Store aliases can exist without a working interpreter).
func FindRuntime(names ...string) (string, error) {
	for _, name := range names {
		for _, dir := range filepath.SplitList(os.Getenv("PATH")) {
			// Match exec.LookPath's refusal to implicitly execute from the current directory.
			if !filepath.IsAbs(dir) {
				continue
			}
			candidate, err := exec.LookPath(filepath.Join(dir, name))
			if err != nil {
				continue
			}
			args := []string{"-I", "-S", "-c", "pass"}
			if strings.Contains(strings.ToLower(name), "powershell") || strings.Contains(strings.ToLower(name), "pwsh") {
				args = []string{"-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"}
			}
			if runtimeStarts(candidate, args) {
				return candidate, nil
			}
		}
	}
	return "", fmt.Errorf("No working runtime found (%s). Install a working runtime or select its executable path; a Store alias may be present but unable to start.", strings.Join(names, ", "))
}

func runtimeStarts(path string, args []string) bool {
	info, err := os.Stat(path)
	if err != nil || info.IsDir() {
		return false
	}
	key := runtimeProbeKey{path, info.Size(), info.ModTime().UnixNano(), strings.Join(args, "\x00"), strings.Join(os.Environ(), "\x00")}
	if cached, ok := runtimeProbes.Load(key); ok {
		result := cached.(runtimeProbeResult)
		if time.Now().Before(result.expires) {
			return result.ok
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, args...)
	// No pipes or buffered output: a broken alias cannot fill memory or hold a drain open.
	ok := cmd.Run() == nil && ctx.Err() == nil
	runtimeProbes.Store(key, runtimeProbeResult{ok, time.Now().Add(time.Minute)})
	return ok
}
