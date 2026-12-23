package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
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
				executable, root, env, resolveErr := ResolveInstalledRuntimeRoot(supportDir)
				if resolveErr != nil || executable != filepath.Join(prefix, pythonRel) || root != appDir {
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
				eval := &PythonPreflightEvaluator{ResolvePython: func() (string, []string, error) {
					return ResolveInstalledRuntimePython(supportDir)
				}}
				executable, env, _, err := eval.ResolvePythonRuntime()
				if err != nil {
					t.Fatal(err)
				}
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

func TestResolveInstalledRuntimeRootPixiCacheActivationOrder(t *testing.T) {
	for _, cached := range []bool{false, true} {
		for _, tc := range []struct {
			name       string
			inherited  string
			missing    bool
			activation map[string]string
			want       string
		}{
			{name: "inherited-missing", missing: true, want: "default"},
			{name: "inherited-empty", want: "default"},
			{name: "inherited-value", inherited: "user-cache", want: "user-cache"},
			{name: "activation-empty-inherited-missing", missing: true, activation: map[string]string{"PIXI_CACHE_DIR": ""}},
			{name: "activation-empty-inherited-empty", activation: map[string]string{"PIXI_CACHE_DIR": ""}},
			{name: "activation-empty-inherited-value", inherited: "user-cache", activation: map[string]string{"PIXI_CACHE_DIR": ""}},
			{name: "activation-value", inherited: "user-cache", activation: map[string]string{"PIXI_CACHE_DIR": "activation-cache"}, want: "activation-cache"},
			{name: "mixed-case-activation-empty", inherited: "user-cache", activation: map[string]string{"pIxI_cAcHe_DiR": ""}, want: "user-cache"},
			{name: "mixed-case-activation-value", inherited: "user-cache", activation: map[string]string{"pIxI_cAcHe_DiR": "activation-cache"}, want: "user-cache"},
		} {
			if !cached && tc.activation != nil {
				continue
			}
			name := "uncached/"
			if cached {
				name = "cached/"
			}
			t.Run(name+tc.name, func(t *testing.T) {
				supportDir := t.TempDir()
				appDir := filepath.Join(supportDir, "runtime", "wgsextract-cli", "app")
				prefix := filepath.Join(appDir, ".pixi", "envs", "default")
				pythonRel := filepath.Join("bin", "python")
				if runtime.GOOS == "windows" {
					pythonRel = "python.exe"
				}
				writeRuntimeFile(t, filepath.Join(prefix, pythonRel), []byte("python"))
				t.Setenv("WGSEXTRACT_APP_DIR", "")
				t.Setenv("WGSEXTRACT_PIXI_BASE_DIR", "")
				t.Setenv("LOCALAPPDATA", filepath.Join(supportDir, "local"))
				t.Setenv("PIXI_CACHE_DIR", tc.inherited)
				if tc.missing {
					if err := os.Unsetenv("PIXI_CACHE_DIR"); err != nil {
						t.Fatal(err)
					}
				}
				if cached {
					raw, err := json.Marshal(pixiActivationDocument{Prefix: prefix, Variables: tc.activation})
					if err != nil {
						t.Fatal(err)
					}
					writeRuntimeFile(t, filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), raw)
				}
				want := tc.want
				if want == "default" {
					want = filepath.Join(supportDir, "runtime", "wgsextract-cli", ".pixi", "cache")
					if runtime.GOOS == "windows" {
						want = filepath.Join(supportDir, "local", "WGSExtractPixi", "cache")
					}
				}
				if runtime.GOOS == "windows" {
					if value, ok := tc.activation["pIxI_cAcHe_DiR"]; ok {
						want = value
					}
				}
				executable, _, env, resolveErr := ResolveInstalledRuntimeRoot(supportDir)
				if resolveErr != nil || executable != filepath.Join(prefix, pythonRel) {
					t.Fatalf("resolved executable %q, want installed Python", executable)
				}
				assertRuntimePixiCache(t, env, []string{want})
			})
		}
	}
}

func TestResolveInstalledRuntimeRootPixiCacheAppOverride(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("POSIX app override uses the app-support runtime cache")
	}
	for _, cached := range []bool{false, true} {
		for _, supportRoot := range []string{"managed", "missing", "blank"} {
			name := "uncached/"
			if cached {
				name = "cached/"
			}
			t.Run(name+supportRoot, func(t *testing.T) {
				root := t.TempDir()
				appDir := filepath.Join(root, "custom", "app")
				prefix := filepath.Join(appDir, ".pixi", "envs", "default")
				writeRuntimeFile(t, filepath.Join(prefix, "bin", "python"), []byte("python"))
				t.Setenv("WGSEXTRACT_APP_DIR", appDir)
				t.Setenv("PIXI_CACHE_DIR", "")
				if err := os.Unsetenv("PIXI_CACHE_DIR"); err != nil {
					t.Fatal(err)
				}
				if cached {
					raw, err := json.Marshal(pixiActivationDocument{Prefix: prefix})
					if err != nil {
						t.Fatal(err)
					}
					writeRuntimeFile(t, filepath.Join(appDir, ".pixi", "wgsextract-activation.json"), raw)
				}
				supportDir := filepath.Join(root, "managed-support")
				var want []string
				if supportRoot == "managed" {
					want = []string{filepath.Join(supportDir, "runtime", "wgsextract-cli", ".pixi", "cache")}
				} else if supportRoot == "missing" {
					supportDir = ""
				} else {
					supportDir = "  "
				}
				executable, resolvedAppDir, env, resolveErr := ResolveInstalledRuntimeRoot(supportDir)
				if resolveErr != nil || executable != filepath.Join(prefix, "bin", "python") || resolvedAppDir != appDir {
					t.Fatalf("resolved (%q, %q), want custom runtime Python and %q", executable, resolvedAppDir, appDir)
				}
				assertRuntimePixiCache(t, env, want)
			})
		}
	}
}

func assertRuntimePixiCache(t *testing.T, env, want []string) {
	t.Helper()
	if env == nil {
		env = os.Environ()
	}
	var values []string
	for _, entry := range env {
		key, value, _ := strings.Cut(entry, "=")
		if key == "PIXI_CACHE_DIR" || (runtime.GOOS == "windows" && strings.EqualFold(key, "PIXI_CACHE_DIR")) {
			values = append(values, value)
		}
	}
	if len(values) != len(want) || (len(want) == 1 && values[0] != want[0]) {
		t.Fatalf("PIXI_CACHE_DIR entries = %q, want %q", values, want)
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

// The fixture is the Pixi 0.82 dev shell's exported variables, with only paths
// parameterized. Resolving a stale record must do filesystem work only.
func TestResolveInstalledRuntimeRootOtherManagedEnvironment(t *testing.T) {
	for _, mode := range []string{"managed", "missing-default", "override", "external", "checkout", "symlink", "windows-spelling", "default", "detached", "detached-default", "detached-other-project"} {
		t.Run(mode, func(t *testing.T) {
			support := filepath.Join(t.TempDir(), "support café")
			app := filepath.Join(support, "runtime", "wgsextract-cli", "app")
			prefix := filepath.Join(app, ".pixi", "envs", "dev")
			pythonRel := filepath.Join("bin", "python")
			if runtime.GOOS == "windows" {
				pythonRel = "python.exe"
			}
			if mode == "external" {
				prefix = filepath.Join(support, "chosen", "dev")
			}
			if mode == "default" {
				prefix = filepath.Join(app, ".pixi", "envs", "default")
			}
			if strings.HasPrefix(mode, "detached") {
				prefix = filepath.Join(support, "detached café", "envs", "dev")
				manifest := filepath.Join(app, "pixi.toml")
				writeRuntimeFile(t, manifest, []byte("[workspace]"))
				environment := "dev"
				if mode == "detached-default" {
					environment = "default"
				}
				if mode == "detached-other-project" {
					manifest = filepath.Join(support, "other", "pixi.toml")
					writeRuntimeFile(t, manifest, []byte("[workspace]"))
				}
				marker, err := json.Marshal(map[string]string{"manifest_path": manifest, "environment_name": environment})
				if err != nil {
					t.Fatal(err)
				}
				writeRuntimeFile(t, filepath.Join(prefix, "conda-meta", "pixi"), marker)
			}
			writeRuntimeFile(t, filepath.Join(prefix, pythonRel), []byte("not executable code"))
			if mode != "missing-default" {
				writeRuntimeFile(t, filepath.Join(app, ".pixi", "envs", "default", pythonRel), []byte("not executable code"))
			}
			if mode == "checkout" {
				writeRuntimeFile(t, filepath.Join(app, ".git"), []byte("gitdir: elsewhere"))
			}
			if mode == "symlink" {
				alias := filepath.Join(support, "linked dev")
				if err := os.Symlink(prefix, alias); err != nil {
					t.Skipf("symlink unavailable: %v", err)
				}
				prefix = alias
			}
			if mode == "windows-spelling" {
				if runtime.GOOS != "windows" {
					t.Skip("Windows path spelling")
				}
				prefix = strings.ToUpper(filepath.ToSlash(prefix))
			}
			raw, err := os.ReadFile("../../../tests/fixtures/pixi-dev-shell.json")
			if err != nil {
				t.Fatal(err)
			}
			var variables map[string]string
			if err := json.Unmarshal(raw, &variables); err != nil {
				t.Fatal(err)
			}
			for k, v := range variables {
				v = strings.ReplaceAll(strings.ReplaceAll(v, "{app}", app), "{pixi}", filepath.Join(support, "pixi"))
				variables[k] = v
				t.Setenv(k, v)
			}
			t.Setenv("WGSEXTRACT_APP_DIR", "")
			if mode == "override" {
				t.Setenv("WGSEXTRACT_APP_DIR", app)
			}
			raw, err = json.Marshal(pixiActivationDocument{Prefix: prefix, Variables: variables})
			if err != nil {
				t.Fatal(err)
			}
			record := filepath.Join(app, ".pixi", "wgsextract-activation.json")
			writeRuntimeFile(t, record, raw)
			got, _, _, resolveErr := ResolveInstalledRuntimeRoot(support)
			preserve := mode == "override" || mode == "external" || mode == "checkout" || mode == "default" || mode == "detached-default" || mode == "detached-other-project"
			if preserve && got != filepath.Join(prefix, pythonRel) {
				t.Fatalf("explicit/default runtime lost: %q", got)
			}
			if !preserve && (got != "" || resolveErr == nil) {
				t.Fatalf("stale activation used: %q; want Setup required", got)
			}
			after, err := os.ReadFile(record)
			if err != nil || string(after) != string(raw) {
				t.Fatal("resolver changed saved activation")
			}
		})
	}
}

func TestStaleRuntimeDoesNotFallBackToActivatedPython(t *testing.T) {
	for _, stale := range []bool{false, true} {
		for _, consumer := range []string{"preflight", "worker"} {
			t.Run(fmt.Sprintf("%s/stale=%t", consumer, stale), func(t *testing.T) {
				root := t.TempDir()
				app := filepath.Join(root, "runtime", "wgsextract-cli", "app")
				prefix := filepath.Join(app, ".pixi", "envs", "dev")
				bin := filepath.Join(prefix, "bin")
				writeRuntimeFile(t, filepath.Join(bin, "placeholder"), []byte("environment directory"))
				t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
				t.Setenv("WGSEXTRACT_APP_DIR", "")
				marker := filepath.Join(root, "started")
				t.Setenv("WGSE_ACTIVATED_RUNTIME_TEST_MARKER", marker)
				raw, err := os.ReadFile("../../../tests/fixtures/pixi-dev-shell.json")
				if err != nil {
					t.Fatal(err)
				}
				var variables map[string]string
				if err = json.Unmarshal(raw, &variables); err != nil {
					t.Fatal(err)
				}
				for k, v := range variables {
					variables[k] = strings.ReplaceAll(strings.ReplaceAll(v, "{app}", app), "{pixi}", filepath.Join(root, "pixi"))
					t.Setenv(k, variables[k])
				}
				if stale {
					raw, err = json.Marshal(pixiActivationDocument{Prefix: prefix, Variables: variables})
					if err != nil {
						t.Fatal(err)
					}
					writeRuntimeFile(t, filepath.Join(app, ".pixi", "wgsextract-activation.json"), raw)
				}
				resolve := func() (string, []string, error) { return ResolveInstalledRuntimePython(root) }
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				args := []string{"-c", "import os,pathlib; pathlib.Path(os.environ['WGSE_ACTIVATED_RUNTIME_TEST_MARKER']).write_text('started'); print('{}')"}
				if consumer == "preflight" {
					eval := &PythonPreflightEvaluator{ResolvePython: resolve, Args: args}
					_, err = eval.LibraryScanQuick(ctx, LibraryScanRequest{})
				} else {
					spawner := &ExecWorkerSpawner{ResolvePython: resolve, Args: args}
					var process WorkerProcess
					process, err = spawner.Spawn(ctx, WorkerLaunchSpec{})
					if err == nil {
						_, _, err = process.Wait()
					}
				}
				_, statErr := os.Stat(marker)
				if stale {
					var requestErr *RequestError
					if !errors.As(err, &requestErr) || requestErr.Code != "setup_required" {
						t.Fatalf("want Setup-required error, got %v", err)
					}
					if !os.IsNotExist(statErr) {
						t.Fatal("started inherited Python")
					}
				} else if statErr != nil {
					t.Fatalf("missing runtime no longer falls back to PATH: %v; %v", statErr, err)
				}
			})
		}
	}
}
