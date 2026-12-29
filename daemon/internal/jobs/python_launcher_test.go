package jobs

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/runner"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func TestIsSafeKillPIDBounds(t *testing.T) {
	cases := []struct {
		pid  int
		want bool
	}{
		{math.MinInt, false},
		{-42, false},
		{-1, false},
		{0, false},
		{1, false},
		{2, true},
		{12345, true},
		{0x7fffffff, true},
	}
	if maxInt64 := int64(math.MaxInt); maxInt64 > int64(math.MaxInt32) {
		overflowPID64 := int64(math.MaxInt32) + 1
		overflowPID := int(overflowPID64)
		cases = append(cases,
			struct {
				pid  int
				want bool
			}{overflowPID, false},
			struct {
				pid  int
				want bool
			}{math.MaxInt, false},
		)
	}
	for _, tc := range cases {
		if got := IsSafeKillPID(tc.pid); got != tc.want {
			t.Errorf("IsSafeKillPID(%d) = %v, want %v", tc.pid, got, tc.want)
		}
	}

	// Verify HardenedPythonProcess.Terminate enforces IsSafeKillPID before invoking terminateTree.
	var called atomic.Int32
	invalidPIDs := []int{-1, 0, 1}
	if maxInt64 := int64(math.MaxInt); maxInt64 > int64(math.MaxInt32) {
		overflowPID64 := int64(math.MaxInt32) + 1
		invalidPIDs = append(invalidPIDs, int(overflowPID64))
	}
	for _, badPID := range invalidPIDs {
		p := &HardenedPythonProcess{
			pid:         badPID,
			grace:       50 * time.Millisecond,
			termTimeout: 200 * time.Millisecond,
			terminateTree: func(_ context.Context, _ int, _ time.Duration) error {
				called.Add(1)
				return nil
			},
		}
		_ = p.Terminate()
	}
	if called.Load() != 0 {
		t.Fatalf("Terminate invoked terminateTree %d times for invalid PIDs", called.Load())
	}
}

func TestRunHardenedPythonScrubsEnvAndPrependsBin(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python interpreter not found")
	}
	pyExec := realPy
	wantBinDir := filepath.Dir(realPy)
	if runtime.GOOS != "windows" {
		wantBinDir = filepath.Join(t.TempDir(), "custom-venv", "bin")
		if err := os.MkdirAll(wantBinDir, 0o755); err != nil {
			t.Fatalf("mkdir custom venv: %v", err)
		}
		pyExec = filepath.Join(wantBinDir, "python3")
		if err := os.Symlink(realPy, pyExec); err != nil {
			t.Fatalf("symlink python: %v", err)
		}
	}

	t.Setenv("GFC_API_TOKEN", "top-secret-token")
	t.Setenv("gfc_custom_secret", "lower-secret")
	script := `import json, os, sys
leaked = sorted(k for k in os.environ if k.upper().startswith("GFC_"))
sys.stdout.write(json.dumps({"leaked": leaked, "path": os.environ.get("PATH", ""), "keep": os.environ.get("WGSE_KEEP", "")}))
`

	// 1. Inherited environment (Env == nil).
	res, err := RunHardenedPython(context.Background(), PythonRunOptions{
		Executable:     pyExec,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 64 << 10,
		MaxStderrBytes: 16 << 10,
	})
	if err != nil {
		t.Fatalf("start RunHardenedPython: %v", err)
	}
	if res.WaitErr != nil {
		t.Fatalf("RunHardenedPython(inherited) failed: err=%v waitErr=%v stderr=%q", err, res.WaitErr, string(res.Stderr))
	}
	var obs struct {
		Leaked []string `json:"leaked"`
		Path   string   `json:"path"`
		Keep   string   `json:"keep"`
	}
	if err := json.Unmarshal(res.Stdout, &obs); err != nil {
		t.Fatalf("unmarshal stdout %q: %v", string(res.Stdout), err)
	}
	if len(obs.Leaked) != 0 {
		t.Fatalf("inherited env leaked GFC_* variables: %v", obs.Leaked)
	}
	parts := filepath.SplitList(obs.Path)
	if len(parts) == 0 || filepath.Clean(parts[0]) != filepath.Clean(wantBinDir) {
		t.Fatalf("expected %q prepended to PATH, got %q", wantBinDir, obs.Path)
	}

	// 2. Explicit custom Env must still scrub GFC_* and promote wantBinDir from
	// later in PATH to index 0 without duplicating it.
	sep := string(os.PathListSeparator)
	otherDir := t.TempDir()
	customEnv := make([]string, 0, len(os.Environ())+3)
	for _, kv := range os.Environ() {
		if k, _, ok := strings.Cut(kv, "="); ok && strings.EqualFold(k, "PATH") {
			continue
		}
		customEnv = append(customEnv, kv)
	}
	customEnv = append(customEnv,
		"PATH="+otherDir+sep+wantBinDir+sep+"/usr/bin",
		"GFC_EXTRA=must-strip",
		"WGSE_KEEP=ok",
	)
	res2, err := RunHardenedPython(context.Background(), PythonRunOptions{
		Executable:     pyExec,
		Args:           []string{"-c", script},
		Env:            customEnv,
		MaxStdoutBytes: 64 << 10,
		MaxStderrBytes: 16 << 10,
	})
	if err != nil {
		t.Fatalf("start RunHardenedPython: %v", err)
	}
	if res2.WaitErr != nil {
		t.Fatalf("RunHardenedPython(custom) failed: err=%v waitErr=%v stderr=%q", err, res2.WaitErr, string(res2.Stderr))
	}
	if err := json.Unmarshal(res2.Stdout, &obs); err != nil {
		t.Fatalf("unmarshal custom stdout %q: %v", string(res2.Stdout), err)
	}
	if len(obs.Leaked) != 0 {
		t.Fatalf("custom env leaked GFC_* variables: %v", obs.Leaked)
	}
	if obs.Keep != "ok" {
		t.Fatalf("expected WGSE_KEEP=ok preserved, got %q", obs.Keep)
	}
	parts2 := filepath.SplitList(obs.Path)
	if len(parts2) == 0 || filepath.Clean(parts2[0]) != filepath.Clean(wantBinDir) {
		t.Fatalf("expected %q promoted to front of PATH, got %q", wantBinDir, obs.Path)
	}
	binCount := 0
	for _, entry := range parts2 {
		if filepath.Clean(entry) == filepath.Clean(wantBinDir) {
			binCount++
		}
	}
	if binCount != 1 {
		t.Fatalf("expected %q exactly once in PATH after promotion, found %d in %q", wantBinDir, binCount, obs.Path)
	}
}

func TestRunHardenedPythonCancelledContextFailsFast(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	_, err := RunHardenedPython(ctx, PythonRunOptions{
		Executable: "nonexistent-python-should-never-run",
		Args:       []string{"-c", "pass"},
	})
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got %v", err)
	}
}

func TestRunHardenedPythonOversizedStdoutTruncatesAndTerminates(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python interpreter not found")
	}

	callerCtx := context.Background()
	script := `import sys, time
sys.stdout.write("A" * 4096)
sys.stdout.flush()
time.sleep(30)
`
	start := time.Now()
	res, err := RunHardenedPython(callerCtx, PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 256,
		MaxStderrBytes: 1024,
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	if !res.StdoutTruncated {
		t.Fatalf("expected StdoutTruncated=true, got false (len=%d)", len(res.Stdout))
	}
	if len(res.Stdout) != 256 {
		t.Fatalf("expected bounded stdout len 256, got %d", len(res.Stdout))
	}
	if callerCtx.Err() != nil {
		t.Fatalf("caller context unexpectedly cancelled: %v", callerCtx.Err())
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("oversized stdout termination took too long: %v", elapsed)
	}
}

func TestRunHardenedPythonDrainsLargeStderrWithoutDeadlock(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python interpreter not found")
	}

	// Write 192 KiB to stderr (larger than Linux's 64 KiB pipe buffer) before writing stdout.
	script := `import sys
sys.stderr.write("E" * (192 * 1024))
sys.stderr.flush()
sys.stdout.write("ok")
sys.stdout.flush()
`
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	res, err := RunHardenedPython(ctx, PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 1024,
		MaxStderrBytes: 4096,
	})
	if err != nil {
		t.Fatalf("start RunHardenedPython: %v", err)
	}
	if res.WaitErr != nil {
		t.Fatalf("RunHardenedPython failed on large stderr: err=%v waitErr=%v", err, res.WaitErr)
	}
	if string(res.Stdout) != "ok" {
		t.Fatalf("expected stdout 'ok', got %q", string(res.Stdout))
	}
	if len(res.Stderr) != 4096 || strings.Trim(string(res.Stderr), "E") != "" {
		t.Fatalf("expected 4096 'E' bytes retained on stderr, got len=%d", len(res.Stderr))
	}
}

func TestPythonPreflightEvaluatorResolvePythonRuntime(t *testing.T) {
	eval := &PythonPreflightEvaluator{
		Cwd: "/tmp/work",
		ResolvePython: func() (string, []string, error) {
			return "/opt/pixi/bin/python", []string{"PIXI_ENV=1"}, nil
		},
	}
	exe, env, cwd, err := eval.ResolvePythonRuntime()
	if err != nil {
		t.Fatal(err)
	}
	if exe != "/opt/pixi/bin/python" {
		t.Fatalf("got exe %q, want /opt/pixi/bin/python", exe)
	}
	if len(env) != 1 || env[0] != "PIXI_ENV=1" {
		t.Fatalf("got env %v, want [PIXI_ENV=1]", env)
	}
	if cwd != "/tmp/work" {
		t.Fatalf("got cwd %q, want /tmp/work", cwd)
	}
	if eval.PythonExecutable() != "/opt/pixi/bin/python" {
		t.Fatalf("PythonExecutable() = %q, want /opt/pixi/bin/python", eval.PythonExecutable())
	}

	// Explicit Executable takes precedence over ResolvePython.
	eval.Executable = "/usr/local/bin/python3"
	eval.Env = []string{"CUSTOM=1"}
	exe, env, _, err = eval.ResolvePythonRuntime()
	if err != nil {
		t.Fatal(err)
	}
	if exe != "/usr/local/bin/python3" || len(env) != 1 || env[0] != "CUSTOM=1" {
		t.Fatalf("explicit Executable/Env not honored: exe=%q env=%v", exe, env)
	}
}

func TestRunHardenedPythonParentExitsEarlyDescendantKilledCrossPlatform(t *testing.T) {
	realPy, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Skip("python interpreter not found")
	}

	infoPath := filepath.Join(t.TempDir(), "early-exit-xplat.json")
	t.Setenv("WGSE_TEST_DESC_INFO", infoPath)

	// Direct parent spawns a descendant inheriting stdout & stderr for 30s, records
	// its PID, and exits immediately (well before the 400ms deadline). On Windows
	// this exercises the CREATE_SUSPENDED + Job Object assignment path; on Unix it
	// exercises process-group teardown.
	script := `import json, os, subprocess, sys
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
tmp = os.environ["WGSE_TEST_DESC_INFO"] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"descendant_pid": gc.pid}, fh)
os.replace(tmp, os.environ["WGSE_TEST_DESC_INFO"])
os._exit(0)
`
	ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
	defer cancel()

	start := time.Now()
	res, err := RunHardenedPython(ctx, PythonRunOptions{
		Executable:     realPy,
		Args:           []string{"-c", script},
		MaxStdoutBytes: 4096,
		MaxStderrBytes: 4096,
	})
	if err != nil {
		t.Fatalf("RunHardenedPython start error: %v", err)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Fatalf("RunHardenedPython hung past deadline when parent exited early: %v", elapsed)
	}
	if res.TerminateErr != nil {
		t.Fatalf("unexpected TerminateErr: %v", res.TerminateErr)
	}

	var info struct {
		DescendantPID int `json:"descendant_pid"`
	}
	raw, err := os.ReadFile(infoPath)
	if err != nil {
		t.Fatalf("read descendant info: %v", err)
	}
	if err := json.Unmarshal(raw, &info); err != nil || info.DescendantPID <= 1 {
		t.Fatalf("invalid descendant info %q: %v", string(raw), err)
	}
	t.Cleanup(func() {
		cleanCtx, cleanCancel := context.WithTimeout(context.Background(), 2*time.Second)
		_ = runner.TerminateProcessTree(cleanCtx, info.DescendantPID, 100*time.Millisecond)
		cleanCancel()
	})

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if runner.ProbeDirectChildLiveness(info.DescendantPID) == runner.ChildLivenessExited {
			return
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("descendant pid %d still alive (liveness=%v) after early parent exit + deadline",
		info.DescendantPID, runner.ProbeDirectChildLiveness(info.DescendantPID))
}

type cancelOnPipeSetupContext struct {
	context.Context
	cancel   context.CancelFunc
	fdDir    string
	baseline int
}

func (c *cancelOnPipeSetupContext) Err() error {
	fds, err := os.ReadDir(c.fdDir)
	if err == nil && len(fds) >= c.baseline+6 {
		c.cancel()
	}
	return c.Context.Err()
}
func TestAbandonedPythonPipeSetupClosesChildEndpoints(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("requires /proc/self/fd")
	}
	py, err := testruntime.Python(t, "python3", "python")
	if err != nil {
		t.Fatal(err)
	}
	oldGC := debug.SetGCPercent(-1)
	defer debug.SetGCPercent(oldGC)
	fds, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	pipeCtx := &cancelOnPipeSetupContext{Context: ctx, cancel: cancel, fdDir: "/proc/self/fd", baseline: len(fds)}
	proc, err := StartHardenedPython(pipeCtx, PythonLaunchOptions{Executable: py, Args: []string{"-c", "pass"}, StdinPipe: true, CaptureStdout: true, CaptureStderr: true})
	if proc != nil {
		_ = proc.Terminate()
		_ = proc.Wait()
		t.Fatal("fixture did not cancel before start")
	}
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("start error = %v", err)
	}
	after, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	if len(after) != len(fds) {
		t.Fatalf("abandoned setup leaked %d descriptors", len(after)-len(fds))
	}
}
