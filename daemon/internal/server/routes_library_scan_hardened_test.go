package server

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

// isolatedPythonExecutable returns an explicit Python interpreter path located inside a
// fresh temporary bin directory (not already on PATH) so tests can assert that the
// hardened launcher prepends that bin directory to PATH while executing real Python.
func isolatedPythonExecutable(t *testing.T) (pyExec string, binDir string) {
	t.Helper()
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python interpreter not found")
	}
	binDir = filepath.Join(t.TempDir(), "isolated-venv", "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatalf("mkdir isolated binDir: %v", err)
	}
	if runtime.GOOS == "windows" {
		// On Windows, symlink creation may require privileges; fall back to realPy
		// and check its own directory.
		return realPy, filepath.Dir(realPy)
	}
	pyExec = filepath.Join(binDir, "python3")
	if err := os.Symlink(realPy, pyExec); err != nil {
		t.Fatalf("symlink python3: %v", err)
	}
	return pyExec, binDir
}

func setupMockScanModules(t *testing.T, suggestPy, planHelperPy string) string {
	t.Helper()
	modRoot := t.TempDir()
	pkgDir := filepath.Join(modRoot, "wgsextract_cli", "server")
	if err := os.MkdirAll(pkgDir, 0o755); err != nil {
		t.Fatalf("mkdir mock package: %v", err)
	}
	if err := os.WriteFile(filepath.Join(modRoot, "wgsextract_cli", "__init__.py"), []byte(""), 0o644); err != nil {
		t.Fatalf("write __init__.py: %v", err)
	}
	if err := os.WriteFile(filepath.Join(pkgDir, "__init__.py"), []byte(""), 0o644); err != nil {
		t.Fatalf("write server/__init__.py: %v", err)
	}
	if suggestPy != "" {
		if err := os.WriteFile(filepath.Join(pkgDir, "library_suggest.py"), []byte(suggestPy), 0o644); err != nil {
			t.Fatalf("write library_suggest.py: %v", err)
		}
	}
	if planHelperPy != "" {
		if err := os.WriteFile(filepath.Join(pkgDir, "plan_helper.py"), []byte(planHelperPy), 0o644); err != nil {
			t.Fatalf("write plan_helper.py: %v", err)
		}
	}
	return modRoot
}

func TestComparisonSlotRunScrubsGFCEnvAndPrependsPythonBin(t *testing.T) {
	pyExec, binDir := isolatedPythonExecutable(t)
	obsPath := filepath.Join(t.TempDir(), "suggest-env.json")

	suggestScript := `import json, os, sys
_ = sys.stdin.read()
leaked = sorted(k for k in os.environ if k.upper().startswith("GFC_"))
with open(os.environ["WGSE_TEST_ENV_OBS"], "w", encoding="utf-8") as fh:
    json.dump({"leaked": leaked, "path": os.environ.get("PATH", "")}, fh)
sys.stdout.write(json.dumps({
    "status": "no_match",
    "reason": None,
    "compared": 0,
    "incomplete": False,
    "matches": [],
}) + "\n")
sys.stdout.flush()
`
	modRoot := setupMockScanModules(t, suggestScript, "")
	// Place binDir AFTER another directory in PATH to prove the hardened launcher
	// promotes binDir to index 0 without duplicating it.
	sep := string(os.PathListSeparator)
	otherDir := t.TempDir()
	t.Setenv("PATH", otherDir+sep+binDir+sep+os.Getenv("PATH"))
	t.Setenv("PYTHONPATH", modRoot)
	t.Setenv("WGSE_TEST_ENV_OBS", obsPath)
	t.Setenv("GFC_API_TOKEN", "secret-api-token-must-be-scrubbed")
	t.Setenv("GFC_UPSTREAM_TOKEN", "secret-upstream-token-must-be-scrubbed")
	t.Setenv("GFC_PORT_FILE", "/tmp/secret-port-file-must-be-scrubbed")
	t.Setenv("gfc_lower_secret", "secret-lower-must-be-scrubbed")

	cs := newComparisonSlot()
	report, herr := cs.Run(context.Background(), pyExec, []byte(`{"root":"r","path":"a.vcf"}`), "11111111-1111-4111-8111-111111111111")
	if herr != nil {
		t.Fatalf("comparisonSlot.Run failed: %+v", herr)
	}
	if report["status"] != "no_match" {
		t.Fatalf("unexpected report: %+v", report)
	}

	raw, err := os.ReadFile(obsPath)
	if err != nil {
		t.Fatalf("read env observation: %v", err)
	}
	var obs struct {
		Leaked []string `json:"leaked"`
		Path   string   `json:"path"`
	}
	if err := json.Unmarshal(raw, &obs); err != nil {
		t.Fatalf("decode env observation: %v", err)
	}
	if len(obs.Leaked) != 0 {
		t.Fatalf("comparisonSlot.Run leaked GFC_* env vars to Python child: %v", obs.Leaked)
	}
	parts := filepath.SplitList(obs.Path)
	if len(parts) == 0 || filepath.Clean(parts[0]) != filepath.Clean(binDir) {
		t.Fatalf("comparisonSlot.Run did not promote Python bin dir %q to front of PATH; got PATH=%q", binDir, obs.Path)
	}
	binCount := 0
	for _, entry := range parts {
		if filepath.Clean(entry) == filepath.Clean(binDir) {
			binCount++
		}
	}
	if binCount != 1 {
		t.Fatalf("comparisonSlot.Run duplicated Python bin dir %q in PATH (%d times): %q", binDir, binCount, obs.Path)
	}
}

func TestDeepScanSubprocessScrubsGFCEnvAndPrependsPythonBin(t *testing.T) {
	pyExec, binDir := isolatedPythonExecutable(t)
	obsPath := filepath.Join(t.TempDir(), "deepscan-env.json")

	planHelperScript := `import json, os, sys
_ = sys.stdin.readline()
leaked = sorted(k for k in os.environ if k.upper().startswith("GFC_"))
with open(os.environ["WGSE_TEST_ENV_OBS"], "w", encoding="utf-8") as fh:
    json.dump({"leaked": leaked, "path": os.environ.get("PATH", ""), "argv": sys.argv[1:]}, fh)
sys.stdout.write(json.dumps({
    "event": "done",
    "plan": {"schema": "wgsextract.mygenomes-plan/1", "scanned": [], "layout": "auto", "origin_mode": "auto", "depth": "deep", "entries": [], "singlets": []},
    "progress": {"folders": 1, "entries": 0, "files": 0},
}) + "\n")
sys.stdout.flush()
`
	modRoot := setupMockScanModules(t, "", planHelperScript)
	sep := string(os.PathListSeparator)
	otherDir := t.TempDir()
	t.Setenv("PATH", otherDir+sep+binDir+sep+os.Getenv("PATH"))
	t.Setenv("PYTHONPATH", modRoot)
	t.Setenv("WGSE_TEST_ENV_OBS", obsPath)
	t.Setenv("GFC_API_TOKEN", "secret-api-token-must-be-scrubbed")
	t.Setenv("GFC_UPSTREAM_TOKEN", "secret-upstream-token-must-be-scrubbed")
	t.Setenv("GFC_PORT_FILE", "/tmp/secret-port-file-must-be-scrubbed")
	t.Setenv("gfc_lower_secret", "secret-lower-must-be-scrubbed")

	cancelCh := make(chan struct{})
	plan, _, cancelled, errPayload := runDeepScanSubprocess(
		context.Background(), pyExec, jobs.LibraryScanRequest{Path: "env-check"}, cancelCh, nil,
	)
	if cancelled || errPayload != nil || plan == nil {
		t.Fatalf("runDeepScanSubprocess failed: plan=%v cancelled=%v err=%v", plan, cancelled, errPayload)
	}

	raw, err := os.ReadFile(obsPath)
	if err != nil {
		t.Fatalf("read env observation: %v", err)
	}
	var obs struct {
		Leaked []string `json:"leaked"`
		Path   string   `json:"path"`
		Argv   []string `json:"argv"`
	}
	if err := json.Unmarshal(raw, &obs); err != nil {
		t.Fatalf("decode env observation: %v", err)
	}
	if len(obs.Leaked) != 0 {
		t.Fatalf("runDeepScanSubprocess leaked GFC_* env vars to Python child: %v", obs.Leaked)
	}
	parts := filepath.SplitList(obs.Path)
	if len(parts) == 0 || filepath.Clean(parts[0]) != filepath.Clean(binDir) {
		t.Fatalf("runDeepScanSubprocess did not promote Python bin dir %q to front of PATH; got PATH=%q", binDir, obs.Path)
	}
	binCount := 0
	for _, entry := range parts {
		if filepath.Clean(entry) == filepath.Clean(binDir) {
			binCount++
		}
	}
	if binCount != 1 {
		t.Fatalf("runDeepScanSubprocess duplicated Python bin dir %q in PATH (%d times): %q", binDir, binCount, obs.Path)
	}
	if !strings.Contains(strings.Join(obs.Argv, " "), "--stream-scan") {
		t.Fatalf("expected --stream-scan arg, got %v", obs.Argv)
	}
}
