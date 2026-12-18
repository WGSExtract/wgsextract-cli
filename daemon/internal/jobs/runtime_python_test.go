package jobs

import (
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestResolveInstalledRuntimeRootBundledPixiHome(t *testing.T) {
	for _, cached := range []bool{false, true} {
		for _, bundled := range []bool{false, true} {
			name := "uncached"
			if cached {
				name = "cached"
			}
			if bundled {
				name += "/bundled"
			} else {
				name += "/external"
			}
			t.Run(name, func(t *testing.T) {
				supportDir := t.TempDir()
				appDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
				prefix := filepath.Join(appDir, ".pixi", "envs", "default")
				if cached {
					// Cached activation can name a detached environment.
					prefix = filepath.Join(supportDir, "detached", "default")
				}
				pythonRel, pixiName := filepath.Join("bin", "python"), "pixi"
				if runtime.GOOS == "windows" {
					pythonRel, pixiName = "python.exe", "pixi.exe"
				}
				writeRuntimeFile(t, filepath.Join(prefix, pythonRel), []byte("python"))
				managedHome := filepath.Join(filepath.Dir(appDir), ".pixi")
				if bundled {
					writeRuntimeFile(t, filepath.Join(managedHome, "bin", pixiName), []byte("pixi"))
				}
				userHome := filepath.Join(supportDir, "users-pixi")
				t.Setenv("WGSEXTRACT_APP_DIR", "")
				t.Setenv("PIXI_HOME", userHome)
				if cached {
					doc := pixiActivationDocument{Prefix: prefix, Variables: map[string]string{"PIXI_HOME": userHome}}
					raw, err := json.Marshal(doc)
					if err != nil {
						t.Fatal(err)
					}
					writeRuntimeFile(t, filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), raw)
				}
				executable, root, env := ResolveInstalledRuntimeRoot(supportDir)
				if executable != filepath.Join(prefix, pythonRel) || root != appDir {
					t.Fatalf("resolved (%q, %q), want runtime Python and %q", executable, root, appDir)
				}
				if env == nil {
					env = os.Environ()
				}
				wantHome := userHome
				if bundled {
					wantHome = managedHome
				}
				var homes []string
				for _, entry := range env {
					key, value, _ := strings.Cut(entry, "=")
					if key == "PIXI_HOME" || (runtime.GOOS == "windows" && strings.EqualFold(key, "PIXI_HOME")) {
						homes = append(homes, value)
					}
				}
				if len(homes) != 1 || homes[0] != wantHome {
					t.Fatalf("PIXI_HOME entries = %q, want only %q", homes, wantHome)
				}
			})
		}
	}
}

func writeRuntimeFile(t *testing.T, path string, contents []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, contents, 0o755); err != nil {
		t.Fatal(err)
	}
}
