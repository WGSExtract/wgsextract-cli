package jobs

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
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
	if err != nil || caps1.Architecture == nil || *caps1.Architecture != "x86_64" {
		t.Fatalf("cold Capabilities failed: caps=%+v err=%v", caps1, err)
	}
	if got := readCounterFile(t, counterPath); got != 3 {
		t.Fatalf("after cold Capabilities: calls = %d, want 3", got)
	}
	*caps1.Architecture = "mutated"
	caps2, err := eval.Capabilities(context.Background(), pctx)
	if err != nil || caps2.Architecture == nil || *caps2.Architecture != "x86_64" {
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

func TestPreflightRuntimeSameSizeSameMtimeReplacement(t *testing.T) {
	path := filepath.Join(t.TempDir(), "python-bin")
	stamp := time.Unix(1700000000, 0)
	write := func(path, content string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(content), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, stamp, stamp); err != nil {
			t.Fatal(err)
		}
	}
	write(path, "v1")
	eval := &PythonPreflightEvaluator{Executable: path}
	before, err := eval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	unchanged, err := eval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil || unchanged.staticKey != before.staticKey {
		t.Fatalf("unstable unchanged runtime: %v", err)
	}
	// Keep the old object alive to prevent inode reuse, including on ReFS.
	replacement := path + ".new"
	write(replacement, "v2")
	if err := os.Rename(path, path+".old"); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(replacement, path); err != nil {
		t.Fatal(err)
	}
	after, err := eval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if before.staticKey == after.staticKey {
		t.Fatal("same-size same-mtime executable replacement reused static key")
	}
	args := append(append([]string(nil), before.args...), "--serve")
	if warmWorkerKeyWithIdentity(before.executable, args, before.cwd, before.bridgeEnv, before.exeIdentity) == warmWorkerKeyWithIdentity(after.executable, args, after.cwd, after.bridgeEnv, after.exeIdentity) {
		t.Fatal("same-size same-mtime executable replacement reused warm worker key")
	}
}

func TestStaticCacheAndWarmPoolInvalidateOnExecutableChange(t *testing.T) {
	// Cross-platform identity check: modifying executable size or mtime changes
	// both staticKey and warmWorkerKey derived from the single resolved runtime.
	tmpDir := t.TempDir()
	dummyExe := filepath.Join(tmpDir, "fake-python-bin")
	if err := os.WriteFile(dummyExe, []byte("v1"), 0o700); err != nil {
		t.Fatalf("write dummy exe: %v", err)
	}
	dummyEval := &PythonPreflightEvaluator{Executable: dummyExe}
	rt1, err := dummyEval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatalf("resolvePreflightRuntime v1: %v", err)
	}
	serveArgs := append(append([]string(nil), rt1.args...), "--serve")
	warm1 := warmWorkerKeyWithIdentity(rt1.executable, serveArgs, rt1.cwd, rt1.bridgeEnv, rt1.exeIdentity)

	// Shift only mtime (same size).
	future := time.Now().Add(5 * time.Second)
	if err := os.Chtimes(dummyExe, future, future); err != nil {
		t.Fatalf("chtimes dummy exe: %v", err)
	}
	rt2, err := dummyEval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatalf("resolvePreflightRuntime v2: %v", err)
	}
	warm2 := warmWorkerKeyWithIdentity(rt2.executable, serveArgs, rt2.cwd, rt2.bridgeEnv, rt2.exeIdentity)
	if rt1.staticKey == rt2.staticKey || warm1 == warm2 {
		t.Fatalf("expected mtime change to invalidate both staticKey and warmKey")
	}

	// Change size at the same path.
	if err := os.WriteFile(dummyExe, []byte("v3-longer-binary"), 0o700); err != nil {
		t.Fatalf("rewrite dummy exe: %v", err)
	}
	rt3, err := dummyEval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatalf("resolvePreflightRuntime v3: %v", err)
	}
	warm3 := warmWorkerKeyWithIdentity(rt3.executable, serveArgs, rt3.cwd, rt3.bridgeEnv, rt3.exeIdentity)
	if rt2.staticKey == rt3.staticKey || warm2 == warm3 {
		t.Fatalf("expected size change to invalidate both staticKey and warmKey")
	}

	if runtime.GOOS == "windows" {
		return
	}

	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable")
	}
	serverScript := filepath.Join(tmpDir, "fake_serve_helper.py")
	counterPath := filepath.Join(tmpDir, "serve_calls.txt")
	serveCode := `import json, os, sys
counter = os.environ["TEST_COUNTER_PATH"]
version = os.environ["TEST_WRAPPER_VERSION"]
serve = "--serve" in sys.argv
if serve:
    sys.stdout.write(json.dumps({"ready": True, "protocol": 1}) + "\n")
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    action = req.get("action")
    with open(counter, "a", encoding="utf-8") as fh:
        fh.write(f"{version}:{action}:{os.getpid()}\n")
    if action == "list_ops":
        data = [{
            "op": version,
            "tool_name": "wgsextract_" + version,
            "command": "inspect",
            "kind": "analysis",
            "summary": "Version " + version,
            "certification": "verified",
        }]
    elif action == "describe_op":
        data = {"op": version, "kind": "query", "summary": "", "certification": "Tested", "command": "", "params": {"pid": os.getpid()}}
    else:
        data = {}
    sys.stdout.write(json.dumps({"ok": True, "data": data}) + "\n")
    sys.stdout.flush()
    if not serve:
        break
`
	if err := os.WriteFile(serverScript, []byte(serveCode), 0o600); err != nil {
		t.Fatalf("write serve script: %v", err)
	}

	wrapperPath := filepath.Join(tmpDir, "fake-python")
	writeWrapper := func(version, padding string) {
		body := fmt.Sprintf("#!/bin/sh\n# %s\nexport TEST_WRAPPER_VERSION=%s\nexec %q %q \"$@\"\n",
			padding, version, pyExec, serverScript)
		if err := os.WriteFile(wrapperPath, []byte(body), 0o700); err != nil {
			t.Fatalf("write wrapper %s: %v", version, err)
		}
	}

	writeWrapper("v1", "p1")
	eval := &PythonPreflightEvaluator{
		Executable: wrapperPath,
		Env:        append(os.Environ(), "TEST_COUNTER_PATH="+counterPath),
		Timeout:    10 * time.Second,
	}
	defer eval.Close()
	pctx := PreflightContext{Allowed: []string{}}

	// 1. Cold ListOperations spawns warm worker #1 and caches v1.
	ops1, err := eval.ListOperations(context.Background(), pctx)
	if err != nil || len(ops1) != 1 || ops1[0].Op != "v1" {
		t.Fatalf("v1 ListOperations failed: ops=%+v err=%v", ops1, err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 {
		eval.pool.mu.Unlock()
		t.Fatalf("expected 1 idle warm worker after v1 call, got %d", len(eval.pool.idle))
	}
	pid1 := eval.pool.idle[0].cmd.Process.Pid
	worker1 := eval.pool.idle[0]
	eval.pool.mu.Unlock()

	// DescribeOperation reuses warm worker #1 (same PID).
	desc1, err := eval.DescribeOperation(context.Background(), "v1", pctx)
	if err != nil || desc1.Op != "v1" || int(desc1.Params["pid"].(float64)) != pid1 {
		t.Fatalf("DescribeOperation did not reuse warm worker pid1=%d: desc=%+v err=%v", pid1, desc1, err)
	}

	// 2. #3216: replace the object while preserving size and mtime.
	//    Both static cache AND stale warm worker #1 must be invalidated so v2
	//    is fetched from a fresh worker and never poisoned by worker #1.
	oldInfo, err := os.Stat(wrapperPath)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(wrapperPath, wrapperPath+".old"); err != nil {
		t.Fatal(err)
	}
	writeWrapper("v2", "p1")
	if err := os.Chtimes(wrapperPath, oldInfo.ModTime(), oldInfo.ModTime()); err != nil {
		t.Fatalf("chtimes wrapper v2: %v", err)
	}
	ops2, err := eval.ListOperations(context.Background(), pctx)
	if err != nil || len(ops2) != 1 || ops2[0].Op != "v2" {
		t.Fatalf("v2 ListOperations returned stale data: ops=%+v err=%v", ops2, err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 {
		eval.pool.mu.Unlock()
		t.Fatalf("expected 1 idle warm worker after v2 replacement, got %d", len(eval.pool.idle))
	}
	pid2 := eval.pool.idle[0].cmd.Process.Pid
	eval.pool.mu.Unlock()
	if pid2 == pid1 {
		t.Fatalf("expected stale warm worker PID %d to be replaced after executable change", pid1)
	}
	select {
	case <-worker1.done:
	case <-time.After(5 * time.Second):
		t.Fatalf("expected evicted stale warm worker PID %d to terminate", pid1)
	}

	// 3. Shift ONLY executable mtime (same size): must invalidate both static
	//    cache and warm worker #2, spawning a fresh worker #3.
	t3 := time.Now().Add(12 * time.Second)
	if err := os.Chtimes(wrapperPath, t3, t3); err != nil {
		t.Fatalf("chtimes wrapper v3: %v", err)
	}
	callsBeforeMtimeBump := readCounterFile(t, counterPath)
	ops3, err := eval.ListOperations(context.Background(), pctx)
	if err != nil || len(ops3) != 1 || ops3[0].Op != "v2" {
		t.Fatalf("ListOperations after mtime bump failed: ops=%+v err=%v", ops3, err)
	}
	if got := readCounterFile(t, counterPath); got != callsBeforeMtimeBump+1 {
		t.Fatalf("expected mtime bump to bypass static cache: calls=%d want %d", got, callsBeforeMtimeBump+1)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 {
		eval.pool.mu.Unlock()
		t.Fatalf("expected 1 idle warm worker after mtime bump, got %d", len(eval.pool.idle))
	}
	pid3 := eval.pool.idle[0].cmd.Process.Pid
	eval.pool.mu.Unlock()
	if pid3 == pid2 {
		t.Fatalf("expected mtime-only change to invalidate warm worker PID %d", pid2)
	}
}

func TestStaticPreflightCacheDetachedFetchClonesContext(t *testing.T) {
	tmpDir := t.TempDir()
	counterPath := filepath.Join(tmpDir, "clone_calls.txt")
	gateDir := filepath.Join(tmpDir, "gates")
	if err := os.MkdirAll(gateDir, 0o700); err != nil {
		t.Fatalf("mkdir gates: %v", err)
	}
	script := `import json, os, sys, time
counter = os.environ["TEST_COUNTER_PATH"]
gate_dir = os.environ["TEST_GATE_DIR"]
req = json.loads(sys.stdin.readline())
action = req.get("action", "")
with open(counter, "a", encoding="utf-8") as fh:
    fh.write(action + "\n")
gate = os.path.join(gate_dir, action + ".go")
deadline = time.monotonic() + 5.0
while not os.path.exists(gate) and time.monotonic() < deadline:
    time.sleep(0.01)
if action == "list_ops":
    data = [{
        "op": "info",
        "tool_name": "wgsextract_info",
        "command": "inspect",
        "kind": "analysis",
        "summary": "Inspect reads",
        "certification": "verified",
    }]
elif action == "capabilities":
    data = {"architecture": "x86_64", "logical_cpus": 4, "memory_bytes": None, "gpu": None}
else:
    data = {}
print(json.dumps({"ok": True, "data": data}))
`
	pyExec, scriptPath := writeFakeStaticPreflightScript(t, script)
	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Args:       []string{scriptPath},
		Env: append(os.Environ(),
			"TEST_COUNTER_PATH="+counterPath,
			"TEST_GATE_DIR="+gateDir,
		),
		Timeout: 10 * time.Second,
	}
	defer eval.Close()
	allowedDir := t.TempDir()

	runCase := func(
		name string,
		action string,
		waitInflight func() bool,
		invoke func(context.Context, PreflightContext) error,
	) {
		t.Helper()
		eval.InvalidateStaticCaches()

		nested := map[string]any{"k": "v1"}
		pctx1 := PreflightContext{
			Allowed:              []string{allowedDir},
			WorkingCopyOverrides: map[string]any{"nested": nested},
			ExpectedIdentity:     &ArtifactIdentity{Dev: 1, Ino: "2", Size: 10, MtimeNs: 20},
		}
		pctx2 := PreflightContext{Allowed: []string{allowedDir}}

		ctx1, cancel1 := context.WithCancel(context.Background())
		err1Ch := make(chan error, 1)
		err2Ch := make(chan error, 1)

		go func() {
			err1Ch <- invoke(ctx1, pctx1)
		}()

		deadline := time.Now().Add(5 * time.Second)
		for !waitInflight() {
			if time.Now().After(deadline) {
				cancel1()
				t.Fatalf("%s: timed out waiting for caller #1 inflight registration", name)
			}
			runtime.Gosched()
		}

		// Coalesce caller #2 onto caller #1's detached fetch, cancel caller #1,
		// and immediately mutate every slice, map, and pointer in caller #1's pctx.
		go func() {
			err2Ch <- invoke(context.Background(), pctx2)
		}()
		cancel1()

		if err1 := <-err1Ch; !errors.Is(err1, context.Canceled) {
			t.Fatalf("%s: expected caller #1 to return context.Canceled, got %v", name, err1)
		}

		for i := 0; i < 500; i++ {
			pctx1.Allowed[0] = fmt.Sprintf("/mutated/%d", i)
			nested["k"] = fmt.Sprintf("mutated-%d", i)
			pctx1.WorkingCopyOverrides["extra"] = i
			pctx1.ExpectedIdentity.Size = int64(100 + i)
		}

		if err := os.WriteFile(filepath.Join(gateDir, action+".go"), []byte("ok"), 0o600); err != nil {
			t.Fatalf("%s: release gate: %v", name, err)
		}

		if err2 := <-err2Ch; err2 != nil {
			t.Fatalf("%s: caller #2 failed after caller #1 cancelled and mutated pctx: %v", name, err2)
		}
	}

	runCase(
		"ListOperations",
		"list_ops",
		func() bool {
			eval.opsCache.mu.Lock()
			defer eval.opsCache.mu.Unlock()
			return len(eval.opsCache.inflight) > 0
		},
		func(ctx context.Context, pctx PreflightContext) error {
			ops, err := eval.ListOperations(ctx, pctx)
			if err != nil {
				return err
			}
			if len(ops) != 1 || ops[0].Op != "info" {
				return fmt.Errorf("unexpected ops: %+v", ops)
			}
			return nil
		},
	)
	runCase(
		"Capabilities",
		"capabilities",
		func() bool {
			eval.capsCache.mu.Lock()
			defer eval.capsCache.mu.Unlock()
			return len(eval.capsCache.inflight) > 0
		},
		func(ctx context.Context, pctx PreflightContext) error {
			caps, err := eval.Capabilities(ctx, pctx)
			if err != nil {
				return err
			}
			if caps.Architecture == nil || *caps.Architecture != "x86_64" {
				return fmt.Errorf("unexpected caps: %+v", caps)
			}
			return nil
		},
	)

	if got := readCounterFile(t, counterPath); got != 2 {
		t.Fatalf("expected exactly 2 coalesced Python calls (1 list_ops + 1 capabilities), got %d", got)
	}
}

func TestResolvePreflightRuntimePreservesNonNilEmptyEnv(t *testing.T) {
	t.Parallel()
	eval := &PythonPreflightEvaluator{
		Executable: "python3",
		Env:        []string{},
	}
	rt, err := eval.resolvePreflightRuntime(t.Context(), nil)
	if err != nil {
		t.Fatalf("resolvePreflightRuntime: %v", err)
	}
	if rt.effectiveEnv == nil {
		t.Fatal("expected non-nil empty env slice to be preserved (not converted to nil)")
	}
	if len(rt.effectiveEnv) != 0 {
		t.Fatalf("expected empty env slice, got %v", rt.effectiveEnv)
	}
}

func BenchmarkExecutableFingerprint(b *testing.B) {
	path, err := os.Executable()
	if err != nil {
		b.Fatal(err)
	}
	for b.Loop() {
		_ = executableFingerprint(path)
	}
}
