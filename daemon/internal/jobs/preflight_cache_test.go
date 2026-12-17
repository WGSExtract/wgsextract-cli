package jobs

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func writeFakeStaticPreflightScript(t *testing.T, script string) (pyExec string, scriptPath string) {
	t.Helper()
	pyExec = findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable")
	}
	scriptPath = filepath.Join(t.TempDir(), "fake_plan_helper.py")
	if err := os.WriteFile(scriptPath, []byte(script), 0o600); err != nil {
		t.Fatalf("write fake script: %v", err)
	}
	return pyExec, scriptPath
}

func readCounterFile(t *testing.T, path string) int {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return 0
		}
		t.Fatalf("read counter file: %v", err)
	}
	lines := strings.Fields(string(raw))
	return len(lines)
}

func TestStaticPreflightCacheHitsAndNeverCachesErrors(t *testing.T) {
	counterPath := filepath.Join(t.TempDir(), "calls.txt")
	failFlagPath := filepath.Join(t.TempDir(), "fail_once.flag")
	if err := os.WriteFile(failFlagPath, []byte("fail"), 0o600); err != nil {
		t.Fatalf("write fail flag: %v", err)
	}

	script := `import json, os, sys
counter = os.environ["TEST_COUNTER_PATH"]
fail_flag = os.environ["TEST_FAIL_FLAG"]
req = json.loads(sys.stdin.readline())
action = req.get("action")
with open(counter, "a", encoding="utf-8") as fh:
    fh.write(action + "\n")
if os.path.exists(fail_flag):
    os.unlink(fail_flag)
    print(json.dumps({"ok": False, "error": {"status": 503, "code": "transient", "message": "boom"}}))
    sys.exit(0)
if action == "list_ops":
    data = [{
        "op": "info",
        "tool_name": "wgsextract_info",
        "command": "inspect",
        "kind": "analysis",
        "summary": "Inspect reads",
        "certification": "verified",
        "input_schema": {"type": "object", "properties": {"input": {"type": "string"}}},
    }]
elif action == "capabilities":
    data = {"architecture": "x86_64", "logical_cpus": 8, "memory_bytes": 1024, "gpu": None}
elif action == "openapi":
    data = {"openapi": "3.1.0", "info": {"title": "test", "version": "1.0"}}
else:
    data = {}
print(json.dumps({"ok": True, "data": data}))
`
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, script)
	baseEnv := append(os.Environ(),
		"TEST_COUNTER_PATH="+counterPath,
		"TEST_FAIL_FLAG="+failFlagPath,
	)
	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Args:       []string{scriptPath},
		Env:        baseEnv,
		Timeout:    10 * time.Second,
	}
	defer eval.Close()
	pctx := PreflightContext{Allowed: []string{}}

	// 1. Transient failure on first ListOperations must NOT be cached.
	if _, err := eval.ListOperations(context.Background(), pctx); err == nil {
		t.Fatal("expected first ListOperations to return transient error")
	}
	if got := readCounterFile(t, counterPath); got != 1 {
		t.Fatalf("after transient error: calls = %d, want 1", got)
	}

	// 2. Retry succeeds and populates cache (count -> 2).
	ops1, err := eval.ListOperations(context.Background(), pctx)
	if err != nil || len(ops1) != 1 || ops1[0].Op != "info" {
		t.Fatalf("second ListOperations failed: ops=%+v err=%v", ops1, err)
	}
	if got := readCounterFile(t, counterPath); got != 2 {
		t.Fatalf("after cold success: calls = %d, want 2", got)
	}

	// Mutate returned slice and schema to prove cached value is defensively cloned.
	ops1[0].Op = "mutated"
	ops1[0].InputSchema["type"] = "mutated"

	// 3. Subsequent ListOperations hits cache without spawning Python (count stays 2).
	ops2, err := eval.ListOperations(context.Background(), pctx)
	if err != nil || len(ops2) != 1 || ops2[0].Op != "info" || ops2[0].InputSchema["type"] != "object" {
		t.Fatalf("cached ListOperations corrupted or failed: ops=%+v err=%v", ops2, err)
	}
	if got := readCounterFile(t, counterPath); got != 2 {
		t.Fatalf("cache hit must not spawn Python: calls = %d, want 2", got)
	}

	// 4. Capabilities is also cached and isolated against caller mutation.
	caps1, err := eval.Capabilities(context.Background(), pctx)
	if err != nil || caps1["architecture"] != "x86_64" {
		t.Fatalf("cold Capabilities failed: caps=%+v err=%v", caps1, err)
	}
	if got := readCounterFile(t, counterPath); got != 3 {
		t.Fatalf("after cold Capabilities: calls = %d, want 3", got)
	}
	caps1["architecture"] = "mutated"
	caps2, err := eval.Capabilities(context.Background(), pctx)
	if err != nil || caps2["architecture"] != "x86_64" {
		t.Fatalf("cached Capabilities corrupted or failed: caps=%+v err=%v", caps2, err)
	}
	if got := readCounterFile(t, counterPath); got != 3 {
		t.Fatalf("Capabilities cache hit must not spawn Python: calls = %d, want 3", got)
	}

	// 5. Explicit invalidation forces a refetch.
	eval.InvalidateStaticCaches()
	if _, err := eval.ListOperations(context.Background(), pctx); err != nil {
		t.Fatalf("ListOperations after invalidation: %v", err)
	}
	if got := readCounterFile(t, counterPath); got != 4 {
		t.Fatalf("after InvalidateStaticCaches: calls = %d, want 4", got)
	}

	// 6. Changing runtime env invalidates the cache key automatically.
	eval.Env = append(append([]string(nil), baseEnv...), "WGSE_CACHE_TEST_EPOCH=2")
	if _, err := eval.ListOperations(context.Background(), pctx); err != nil {
		t.Fatalf("ListOperations after env change: %v", err)
	}
	if got := readCounterFile(t, counterPath); got != 5 {
		t.Fatalf("after env change: calls = %d, want 5", got)
	}
}

func TestStaticPreflightCacheCoalescesConcurrentCallers(t *testing.T) {
	counterPath := filepath.Join(t.TempDir(), "concurrent_calls.txt")
	script := `import json, os, sys, time
counter = os.environ["TEST_COUNTER_PATH"]
req = json.loads(sys.stdin.readline())
with open(counter, "a", encoding="utf-8") as fh:
    fh.write(req.get("action", "") + "\n")
time.sleep(0.15)
data = [{
    "op": "info",
    "tool_name": "wgsextract_info",
    "command": "inspect",
    "kind": "analysis",
    "summary": "Inspect reads",
    "certification": "verified",
}]
print(json.dumps({"ok": True, "data": data}))
`
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, script)
	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Args:       []string{scriptPath},
		Env:        append(os.Environ(), "TEST_COUNTER_PATH="+counterPath),
		Timeout:    10 * time.Second,
	}
	defer eval.Close()
	pctx := PreflightContext{Allowed: []string{}}

	const workers = 8
	var wg sync.WaitGroup
	errs := make(chan error, workers)
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			ops, err := eval.ListOperations(context.Background(), pctx)
			if err != nil {
				errs <- err
				return
			}
			if len(ops) != 1 || ops[0].Op != "info" {
				errs <- os.ErrInvalid
				return
			}
			// Mutate our local copy concurrently to verify -race isolation.
			ops[0].Op = "caller-" + strconv.Itoa(idx)
		}(i)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent ListOperations failed: %v", err)
	}
	if got := readCounterFile(t, counterPath); got != 1 {
		t.Fatalf("expected 8 concurrent cold callers to coalesce into 1 Python call, got %d", got)
	}
}
