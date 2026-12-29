//go:build windows

package server

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func cliWriteConfigWindows(t *testing.T, path string) ([]byte, error) {
	t.Helper()
	python, err := testruntime.Python(t, "python", "python3")
	if err != nil {
		t.Fatal(err)
	}
	src, err := filepath.Abs(filepath.Join("..", "..", "..", "src"))
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), python, "-c", `
import sys
from wgsextract_cli.core._atomic_write import atomic_write
atomic_write(sys.argv[1], b'cpu_threads = 4\n')
`, path)
	cmd.Env = append(os.Environ(), "PYTHONPATH="+src)
	return cmd.CombinedOutput()
}

func TestReadOnlyConfigWritersWindows(t *testing.T) {
	for _, writer := range []string{"app settings", "remote access", "CLI"} {
		t.Run(writer, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "config.toml")
			const original = "cpu_threads = 2\n"
			if err := os.WriteFile(path, []byte(original), 0o400); err != nil {
				t.Fatal(err)
			}
			var err error
			switch writer {
			case "app settings":
				err = auth.WithSettingsFileLock(path, func(target string) error {
					return writeConfigTOMLDocAtomically(target, map[string]any{"cpu_threads": 4})
				})
			case "remote access":
				err = auth.WriteRemoteAccessConfig(path, false, "")
			case "CLI":
				var output []byte
				output, err = cliWriteConfigWindows(t, path)
				t.Logf("CLI output: %s", output)
				if !strings.Contains(string(output), "PermissionError") || !strings.Contains(string(output), "os.replace(staged, final)") {
					t.Fatalf("CLI did not reach read-only replacement: %s", output)
				}
			}
			if err == nil {
				t.Fatal("writer replaced a read-only config")
			}
			if writer != "CLI" && !errors.Is(err, os.ErrPermission) {
				t.Fatalf("writer failed for a reason other than permissions: %v", err)
			}
			t.Logf("read-only config refused: %v", err)
			if raw, readErr := os.ReadFile(path); readErr != nil || string(raw) != original {
				t.Fatalf("original config changed: %q (%v)", raw, readErr)
			}
		})
	}
}
