package testhome_test

import (
	"encoding/json"
	"go/parser"
	"go/token"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome"
)

func TestRunRejectsDefaultActivityAndPreservesExitStatus(t *testing.T) {
	for _, tc := range []struct {
		name       string
		write      bool
		exit, want int
	}{
		{name: "clean"}, {name: "default-activity", write: true, want: 1},
		{name: "test-failure", exit: 7, want: 7}, {name: "both", write: true, exit: 7, want: 7},
	} {
		t.Run(tc.name, func(t *testing.T) {
			report := filepath.Join(t.TempDir(), "environment.json")
			cmd := exec.Command(os.Args[0], "-test.run=^TestRunHelperProcess$")
			cmd.Env = append(os.Environ(), "GO_TESTHOME_REPORT="+report, "GO_TESTHOME_WRITE="+strconv.FormatBool(tc.write), "GO_TESTHOME_EXIT="+strconv.Itoa(tc.exit))
			out, err := cmd.CombinedOutput()
			code := 0
			if err != nil {
				if exit, ok := err.(*exec.ExitError); ok {
					code = exit.ExitCode()
				} else {
					t.Fatal(err)
				}
			}
			if code != tc.want {
				t.Fatalf("exit=%d want=%d: %s", code, tc.want, out)
			}
			if strings.Contains(string(out), "default server-activity location was used") != tc.write {
				t.Fatalf("guard diagnostic: %s", out)
			}
			raw, err := os.ReadFile(report)
			if err != nil {
				t.Fatal(err)
			}
			var env map[string]string
			if err := json.Unmarshal(raw, &env); err != nil {
				t.Fatal(err)
			}
			home := env["HOME"]
			for key, path := range env {
				rel, err := filepath.Rel(home, path)
				if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
					t.Errorf("%s outside isolated home: %q", key, path)
				}
			}
			if _, err := os.Stat(home); !os.IsNotExist(err) {
				t.Fatalf("isolated home not removed: %v", err)
			}
		})
	}
}

func TestRunHelperProcess(t *testing.T) {
	report := os.Getenv("GO_TESTHOME_REPORT")
	if report == "" {
		return
	}
	code := testhome.Run(func() int {
		env := map[string]string{"activity": jobs.DefaultServerActivityDir()}
		for _, key := range []string{"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "WIN_PD_OVERRIDE_LOCAL_APPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"} {
			env[key] = os.Getenv(key)
		}
		raw, err := json.Marshal(env)
		if err != nil {
			panic(err)
		}
		if err := os.WriteFile(report, raw, 0o600); err != nil {
			panic(err)
		}
		if os.Getenv("GO_TESTHOME_WRITE") == "true" {
			if err := os.MkdirAll(jobs.DefaultServerActivityDir(), 0o700); err != nil {
				panic(err)
			}
		}
		code, err := strconv.Atoi(os.Getenv("GO_TESTHOME_EXIT"))
		if err != nil {
			panic(err)
		}
		return code
	}, jobs.DefaultServerActivityDir)
	os.Exit(code)
}

func TestOnlyTestFilesImportTesthome(t *testing.T) {
	// Parse all platforms, not just the host build, to keep this helper out of binaries.
	err := filepath.WalkDir(filepath.Join("..", ".."), func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return nil
		}
		f, err := parser.ParseFile(token.NewFileSet(), path, nil, parser.ImportsOnly)
		if err != nil {
			return err
		}
		for _, imp := range f.Imports {
			name, err := strconv.Unquote(imp.Path.Value)
			if err != nil {
				return err
			}
			if name == "github.com/WGSExtract/wgsextract-cli/daemon/internal/testhome" {
				t.Errorf("production file %s imports test-only testhome", path)
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
}
