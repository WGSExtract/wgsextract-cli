// Package testruntime distinguishes optional test prerequisites from broken installations.
package testruntime

import (
	"os/exec"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
)

// Python returns ErrNotFound only if no interpreter is installed. A broken
// alias can fall through to a working interpreter, but cannot turn a test green.
func Python(t *testing.T, names ...string) (string, error) {
	t.Helper()
	for _, name := range names {
		if _, err := exec.LookPath(name); err == nil {
			found, err := runner.FindRuntime(t.Context(), names...)
			if err != nil {
				t.Fatal(err)
			}
			return found, nil
		}
	}
	return "", exec.ErrNotFound
}
