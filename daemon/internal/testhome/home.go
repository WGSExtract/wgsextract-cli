// Package testhome isolates user directories for daemon tests only.
// Production packages must not import it.
package testhome

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// Run isolates package-wide defaults without supplying job-manager options.
// A default activity directory left behind is a missing explicit fixture option,
// even if every test passed. Tests of default discovery may use their own t.Setenv.
func Run(run func() int, activityDir func() string) int {
	// Preserve Go tool caches for tests that launch subprocesses after HOME changes.
	if goTool, err := exec.LookPath("go"); err == nil && (os.Getenv("GOCACHE") == "" || os.Getenv("GOMODCACHE") == "" || os.Getenv("GOPATH") == "") {
		out, err := exec.Command(goTool, "env", "GOCACHE", "GOMODCACHE", "GOPATH").Output()
		if err != nil {
			fmt.Fprintln(os.Stderr, "testhome: resolve Go caches:", err)
			return 1
		}
		values := strings.Split(strings.TrimSpace(string(out)), "\n")
		if len(values) != 3 {
			fmt.Fprintln(os.Stderr, "testhome: invalid Go cache paths")
			return 1
		}
		for i, key := range []string{"GOCACHE", "GOMODCACHE", "GOPATH"} {
			if err := os.Setenv(key, strings.TrimSpace(values[i])); err != nil {
				fmt.Fprintln(os.Stderr, err)
				return 1
			}
		}
	}
	home, err := os.MkdirTemp("", "daemon-test-home-*")
	if err != nil {
		fmt.Fprintln(os.Stderr, "testhome:", err)
		return 1
	}
	defer os.RemoveAll(home)
	// Canonical paths keep fixture isolation compatible with confined stores on macOS.
	home, err = filepath.EvalSymlinks(home)
	if err != nil {
		fmt.Fprintln(os.Stderr, "testhome:", err)
		return 1
	}
	for key, path := range environment(home) {
		if err := os.MkdirAll(path, 0o700); err != nil {
			fmt.Fprintln(os.Stderr, "testhome:", err)
			return 1
		}
		if err := os.Setenv(key, path); err != nil {
			fmt.Fprintln(os.Stderr, "testhome:", err)
			return 1
		}
	}
	// Capture before tests temporarily override environment variables.
	activity := activityDir()
	code := run()
	if _, err := os.Lstat(activity); !os.IsNotExist(err) {
		fmt.Fprintln(os.Stderr, "testhome: default server-activity location was used; pass an explicit ServerActivityDir in the test fixture")
		if err != nil {
			fmt.Fprintln(os.Stderr, "testhome:", err)
		}
		if code == 0 {
			code = 1
		}
	}
	return code
}

// Isolate gives intentional default-discovery tests a private home distinct from
// the package guard. Ordinary manager fixtures must pass explicit options instead.
func Isolate(t *testing.T) string {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	for key, path := range environment(home) {
		if err := os.MkdirAll(path, 0o700); err != nil {
			t.Fatal(err)
		}
		t.Setenv(key, path)
	}
	return home
}

func environment(home string) map[string]string {
	env := make(map[string]string)
	for key, rel := range map[string]string{
		"HOME": ".", "USERPROFILE": ".", "APPDATA": "roaming", "LOCALAPPDATA": "local",
		"WIN_PD_OVERRIDE_LOCAL_APPDATA": "local",
		"XDG_CONFIG_HOME":               "config", "XDG_STATE_HOME": "state", "XDG_DATA_HOME": "data", "XDG_CACHE_HOME": "cache",
		"TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
	} {
		env[key] = filepath.Join(home, rel)
	}
	return env
}
