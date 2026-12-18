package jobs

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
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

func TestResolveInstalledRuntimeRootPixiCache(t *testing.T) {
	for _, cached := range []bool{false, true} {
		for _, override := range []string{"default", "base-dir", "inherited", "activation"} {
			if !cached && override == "activation" {
				continue
			}
			name := "uncached/" + override
			if cached {
				name = "cached/" + override
			}
			t.Run(name, func(t *testing.T) {
				supportDir := t.TempDir()
				appDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
				prefix := filepath.Join(appDir, ".pixi", "envs", "default")
				pythonRel := filepath.Join("bin", "python")
				if runtime.GOOS == "windows" {
					pythonRel = "python.exe"
				}
				if cached {
					prefix = filepath.Join(supportDir, "detached", "default")
				}
				// Use this test binary as an offline child process, not a real
				// Python/Pixi install. The real resolver must select and activate it.
				testExe, err := os.Executable()
				if err != nil {
					t.Fatal(err)
				}
				executableBytes, err := os.ReadFile(testExe)
				if err != nil {
					t.Fatal(err)
				}
				writeRuntimeFile(t, filepath.Join(prefix, pythonRel), executableBytes)
				t.Setenv("WGSEXTRACT_APP_DIR", "")
				t.Setenv("HOME", filepath.Join(supportDir, "home"))
				t.Setenv("USERPROFILE", filepath.Join(supportDir, "home"))
				t.Setenv("LOCALAPPDATA", filepath.Join(supportDir, "local"))
				t.Setenv("WGSEXTRACT_PIXI_BASE_DIR", "")
				t.Setenv("PIXI_CACHE_DIR", "")
				t.Setenv("WGSE_RUNTIME_CACHE_ENV_FIXTURE", "1")
				want := filepath.Join(filepath.Dir(appDir), ".pixi", "cache")
				if runtime.GOOS == "windows" {
					want = filepath.Join(supportDir, "local", "WGSExtractPixi", "cache")
				}
				if override == "base-dir" {
					base := filepath.Join(supportDir, "custom pixi base")
					t.Setenv("WGSEXTRACT_PIXI_BASE_DIR", base)
					if runtime.GOOS == "windows" {
						want = filepath.Join(base, "cache")
					}
				}
				variables := map[string]string{"CONDA_PREFIX": prefix}
				if override == "inherited" {
					want = filepath.Join(supportDir, "user cache")
					t.Setenv("PIXI_CACHE_DIR", want)
				} else if override == "activation" {
					want = filepath.Join(supportDir, "activation cache")
					variables["PIXI_CACHE_DIR"] = want
				}
				if cached {
					raw, err := json.Marshal(pixiActivationDocument{Prefix: prefix, Path: []string{filepath.Dir(filepath.Join(prefix, pythonRel))}, Variables: variables})
					if err != nil {
						t.Fatal(err)
					}
					writeRuntimeFile(t, filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), raw)
				}
				eval := &PythonPreflightEvaluator{ResolvePython: func() (string, []string) {
					return ResolveInstalledRuntimePython(supportDir)
				}}
				executable, env, _ := eval.ResolvePythonRuntime()
				ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
				defer cancel()
				result, err := RunHardenedPython(ctx, PythonRunOptions{
					Executable:     executable,
					Args:           []string{"-test.run=^TestInstalledRuntimeCacheEnvProcess$"},
					Env:            env,
					MaxStdoutBytes: 16 << 10,
					MaxStderrBytes: 16 << 10,
				})
				if err != nil {
					t.Fatal(err)
				}
				if result.WaitErr != nil {
					t.Fatalf("child failed: %v; stderr=%s", result.WaitErr, result.Stderr)
				}
				var got string
				if err := json.Unmarshal(result.Stdout, &got); err != nil {
					t.Fatalf("child output %q: %v", result.Stdout, err)
				}
				t.Logf("native child PIXI_CACHE_DIR=%q; want %q", got, want)
				if got != want {
					t.Fatalf("native child PIXI_CACHE_DIR=%q, want %q", got, want)
				}
			})
		}
	}
}

func TestInstalledRuntimeCacheEnvProcess(t *testing.T) {
	if os.Getenv("WGSE_RUNTIME_CACHE_ENV_FIXTURE") != "1" {
		return
	}
	if err := json.NewEncoder(os.Stdout).Encode(os.Getenv("PIXI_CACHE_DIR")); err != nil {
		os.Exit(1)
	}
	os.Exit(0)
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
