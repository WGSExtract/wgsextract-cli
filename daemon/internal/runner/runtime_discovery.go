package runner

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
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
var runtimeProbesMu sync.Mutex

// FindRuntime preserves PATH priority on slow starts. Only a failed launch or
// nonzero exit justifies switching interpreters.
func FindRuntime(ctx context.Context, names ...string) (string, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	budget, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	seen := make(map[string]bool)
	cwd, _ := os.Getwd()
	for _, name := range names {
		args := []string{"-I", "-S", "-c", "pass"}
		base := strings.TrimSuffix(strings.ToLower(name), ".exe")
		shell := base == "powershell" || base == "pwsh"
		if shell {
			args = []string{"-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"}
			if runtime.GOOS == "windows" {
				name = base + ".exe"
			}
		}
		for _, dir := range filepath.SplitList(os.Getenv("PATH")) {
			if err := ctx.Err(); err != nil {
				return "", err
			}
			if !filepath.IsAbs(dir) || shell && strings.EqualFold(filepath.Clean(dir), cwd) {
				continue
			}
			candidate, err := exec.LookPath(filepath.Join(dir, name))
			if err != nil || seen[candidate] {
				continue
			}
			if shell && runtime.GOOS == "windows" && !strings.EqualFold(filepath.Ext(candidate), ".exe") {
				continue
			}
			seen[candidate] = true
			if budget.Err() != nil {
				return candidate, nil
			}
			ok, inconclusive := runtimeStarts(budget, candidate, args)
			if err := ctx.Err(); err != nil {
				return "", err
			}
			if ok || inconclusive {
				return candidate, nil
			}
		}
	}
	return "", fmt.Errorf("No working runtime found (%s). Install a working runtime or select its executable path; a Store alias may be present but unable to start.", strings.Join(names, ", "))
}

func runtimeStarts(parent context.Context, path string, args []string) (ok, inconclusive bool) {
	info, err := os.Stat(path)
	if err != nil || info.IsDir() {
		return false, false
	}
	key := runtimeProbeKey{path, info.Size(), info.ModTime().UnixNano(), strings.Join(args, "\x00"), strings.Join(os.Environ(), "\x00")}
	runtimeProbesMu.Lock()
	now := time.Now()
	runtimeProbes.Range(func(k, v any) bool {
		old := k.(runtimeProbeKey)
		if !now.Before(v.(runtimeProbeResult).expires) || (old.path == path && old != key) {
			runtimeProbes.Delete(k)
		}
		return true
	})
	runtimeProbesMu.Unlock()
	if cached, ok := runtimeProbes.Load(key); ok {
		result := cached.(runtimeProbeResult)
		if time.Now().Before(result.expires) {
			return result.ok, false
		}
	}
	ctx, cancel := context.WithTimeout(parent, 2*time.Second)
	defer cancel()
	if ctx.Err() != nil {
		return false, true
	}
	// No pipes: a wrapper cannot fill a buffer or hold a drain open.
	cmd := exec.Command(path, args...)
	tree, err := StartProcessInTree(cmd, false)
	if err != nil {
		return false, ctx.Err() != nil
	}
	defer tree.Close()
	// Keep the PID pinned until the tree is stopped; cmd.Wait reaps it.
	exited := make(chan error, 1)
	pid := cmd.Process.Pid
	go func() { exited <- WaitDirectChildWithoutReap(pid) }()
	select {
	case err := <-exited:
		inconclusive = err != nil
	case <-ctx.Done():
		inconclusive = true
	}
	if inconclusive {
		if tree != nil {
			_ = tree.Terminate(context.Background())
		} else {
			cleanup, stop := context.WithTimeout(context.Background(), time.Second)
			_ = TerminateProcessTree(cleanup, pid, 0)
			stop()
		}
		_ = cmd.Process.Kill()
	}
	ok = cmd.Wait() == nil
	if inconclusive || ctx.Err() != nil {
		return false, true
	}
	runtimeProbesMu.Lock()
	count := 0
	runtimeProbes.Range(func(k, v any) bool { count++; return true })
	if count >= 128 {
		runtimeProbes.Range(func(k, v any) bool { runtimeProbes.Delete(k); return false })
	}
	runtimeProbes.Store(key, runtimeProbeResult{ok, time.Now().Add(time.Minute)})
	runtimeProbesMu.Unlock()
	return ok, false
}
