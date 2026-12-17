package jobs

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"testing"
	"time"
)

func TestWarmPreflightPoolReusesWorkerAndRecoversAfterDeath(t *testing.T) {
	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable")
	}

	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Timeout:    15 * time.Second,
	}
	defer eval.Close()
	pctx := PreflightContext{Allowed: []string{}}

	// 1. Cold call spawns a persistent worker (use DescribeOperation so we
	// exercise the warm worker pool rather than the static ListOperations cache).
	desc1, err := eval.DescribeOperation(context.Background(), "tools/list", pctx)
	if err != nil || len(desc1) == 0 {
		t.Fatalf("cold DescribeOperation failed: len=%d err=%v", len(desc1), err)
	}

	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 {
		eval.pool.mu.Unlock()
		t.Fatalf("expected 1 idle warm worker after cold call, got %d", len(eval.pool.idle))
	}
	firstPID := eval.pool.idle[0].cmd.Process.Pid
	eval.pool.mu.Unlock()

	// 2. Warm call reuses the exact same worker PID.
	t0 := time.Now()
	desc2, err := eval.DescribeOperation(context.Background(), "tools/list", pctx)
	warmDur := time.Since(t0)
	if err != nil || len(desc2) != len(desc1) {
		t.Fatalf("warm DescribeOperation failed: len=%d err=%v", len(desc2), err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 || eval.pool.idle[0].cmd.Process.Pid != firstPID {
		eval.pool.mu.Unlock()
		t.Fatalf("expected warm worker PID %d to be reused", firstPID)
	}
	workerToKill := eval.pool.idle[0]
	eval.pool.mu.Unlock()
	t.Logf("warm DescribeOperation completed in %v (same PID %d)", warmDur, firstPID)

	// 3. Kill the idle worker externally; next call must recover transparently with a fresh PID.
	_ = workerToKill.cmd.Process.Signal(os.Kill)
	<-workerToKill.exited
	desc3, err := eval.DescribeOperation(context.Background(), "tools/list", pctx)
	if err != nil || len(desc3) != len(desc1) {
		t.Fatalf("recovery DescribeOperation after idle worker death failed: len=%d err=%v", len(desc3), err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 || eval.pool.idle[0].cmd.Process.Pid == firstPID {
		eval.pool.mu.Unlock()
		t.Fatalf("expected fresh worker PID after recovery")
	}
	eval.pool.mu.Unlock()

	// 4. Close() tears down all idle workers cleanly and rejects subsequent acquisition.
	eval.Close()
	eval.pool.mu.Lock()
	remaining := len(eval.pool.idle)
	active := len(eval.pool.active)
	eval.pool.mu.Unlock()
	if remaining != 0 || active != 0 {
		t.Fatalf("expected 0 idle and 0 active workers after Close(), got idle=%d active=%d", remaining, active)
	}
	if _, err := eval.ListOperations(context.Background(), pctx); err == nil {
		t.Fatalf("expected ListOperations after Close() to fail")
	}
	if _, err := eval.DescribeOperation(context.Background(), "tools/list", pctx); err == nil {
		t.Fatalf("expected DescribeOperation after Close() to fail")
	}
}

func TestWarmWorkerKeyCanonicalizesEnvOrder(t *testing.T) {
	k1 := warmWorkerKey("/bin/python", []string{"-m", "mod", "--serve"}, "/work", []string{"B=2", "A=1", "A=3", "=D:=D:\\b", "=C:=C:\\a"})
	k2 := warmWorkerKey("/bin/python", []string{"-m", "mod", "--serve"}, "/work", []string{"=C:=C:\\a", "A=1", "A=3", "=D:=D:\\b", "B=2"})
	if k1 != k2 {
		t.Fatalf("expected canonical env key to ignore slice order: %s != %s", k1, k2)
	}
	kDriveChanged := warmWorkerKey("/bin/python", []string{"-m", "mod", "--serve"}, "/work", []string{"=C:=C:\\other", "A=3", "=D:=D:\\b", "B=2"})
	if k1 == kDriveChanged {
		t.Fatalf("expected distinct Windows per-drive env entries (=C: vs =D:) not to collide")
	}
	k3 := warmWorkerKey("/bin/python", []string{"-m", "other", "--serve"}, "/work", []string{"B=2", "A=1", "A=3", "=D:=D:\\b", "=C:=C:\\a"})
	if k1 == k3 {
		t.Fatalf("expected resolved args to participate in warmWorkerKey")
	}
}

func TestIsIdempotentPreflightActionExcludesMutations(t *testing.T) {
	if !isIdempotentPreflightAction(preflightActionListOps) || !isIdempotentPreflightAction(preflightActionLookup) {
		t.Fatalf("expected read-only actions to be idempotent")
	}
	if isIdempotentPreflightAction(preflightActionRemoveWorkingCopy) || isIdempotentPreflightAction(preflightActionLibraryImport) {
		t.Fatalf("mutating actions must never be retried after write")
	}
}

func TestPreflightActionsMatchPythonPlanHelperParity(t *testing.T) {
	// Parse src/wgsextract_cli/server/plan_helper.py PREFLIGHT_ACTIONS and verify
	// 1:1 parity with Go's preflightActionIdempotent map (both names and idempotency flags).
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "src", "wgsextract_cli", "server", "plan_helper.py"))
	if err != nil {
		t.Fatalf("read plan_helper.py: %v", err)
	}
	src := string(raw)
	constRe := regexp.MustCompile(`(?m)^(ACTION_[A-Z0-9_]+)\s*=\s*"([a-z0-9_]+)"`)
	pyConsts := map[string]string{}
	for _, m := range constRe.FindAllStringSubmatch(src, -1) {
		pyConsts[m[1]] = m[2]
	}
	if len(pyConsts) == 0 {
		t.Fatal("failed to parse ACTION_* constants from plan_helper.py")
	}
	blockRe := regexp.MustCompile(`(?s)PREFLIGHT_ACTIONS:\s*dict\[str,\s*bool\]\s*=\s*\{(.*?)\n\}`)
	bm := blockRe.FindStringSubmatch(src)
	if bm == nil {
		t.Fatal("failed to locate PREFLIGHT_ACTIONS in plan_helper.py")
	}
	entryRe := regexp.MustCompile(`(ACTION_[A-Z0-9_]+)\s*:\s*(True|False)`)
	pyActions := map[string]bool{}
	for _, m := range entryRe.FindAllStringSubmatch(bm[1], -1) {
		actionName, ok := pyConsts[m[1]]
		if !ok {
			t.Fatalf("unknown Python constant %s in PREFLIGHT_ACTIONS", m[1])
		}
		pyActions[actionName] = (m[2] == "True")
	}
	if len(pyActions) != len(preflightActionIdempotent) {
		t.Fatalf("action count mismatch: Python=%d Go=%d", len(pyActions), len(preflightActionIdempotent))
	}
	for name, pyIdem := range pyActions {
		goIdem, exists := preflightActionIdempotent[name]
		if !exists {
			t.Errorf("Python preflight action %q missing from Go preflightActionIdempotent", name)
			continue
		}
		if goIdem != pyIdem {
			t.Errorf("idempotency mismatch for action %q: Python=%v Go=%v", name, pyIdem, goIdem)
		}
	}
	for name := range preflightActionIdempotent {
		if _, exists := pyActions[name]; !exists {
			t.Errorf("Go preflight action %q missing from Python PREFLIGHT_ACTIONS", name)
		}
	}
}

func TestWarmPreflightPoolExtendedIdleTTLAndPrewarmLifecycle(t *testing.T) {
	if warmPreflightIdleTTL < 5*time.Minute {
		t.Fatalf("expected warmPreflightIdleTTL >= 5m, got %v", warmPreflightIdleTTL)
	}

	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable")
	}

	eval := &PythonPreflightEvaluator{
		Executable: pyExec,
		Timeout:    15 * time.Second,
	}
	defer eval.Close()

	// 1. Prewarm spawns one persistent worker and deduplicates repeat calls.
	if err := eval.Prewarm(context.Background()); err != nil {
		t.Fatalf("Prewarm failed: %v", err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 {
		eval.pool.mu.Unlock()
		t.Fatalf("expected 1 prewarmed idle worker, got %d", len(eval.pool.idle))
	}
	prewarmedPID := eval.pool.idle[0].cmd.Process.Pid
	// Simulate 90s of idle time (beyond the old 60s TTL) and prove reapExpired keeps it alive.
	eval.pool.idle[0].lastUsed = time.Now().Add(-90 * time.Second)
	eval.pool.mu.Unlock()

	eval.pool.reapExpired()
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 || eval.pool.idle[0].cmd.Process.Pid != prewarmedPID {
		eval.pool.mu.Unlock()
		t.Fatalf("expected prewarmed worker PID %d to survive 90s idle under %v TTL", prewarmedPID, warmPreflightIdleTTL)
	}
	eval.pool.mu.Unlock()

	// Second Prewarm call must be a no-op because a live worker already exists.
	if err := eval.Prewarm(context.Background()); err != nil {
		t.Fatalf("second Prewarm failed: %v", err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 || eval.pool.idle[0].cmd.Process.Pid != prewarmedPID {
		eval.pool.mu.Unlock()
		t.Fatalf("expected second Prewarm not to spawn duplicate worker")
	}
	eval.pool.mu.Unlock()

	// First real request reuses the prewarmed worker PID.
	ops, err := eval.ListOperations(context.Background(), PreflightContext{Allowed: []string{}})
	if err != nil || len(ops) == 0 {
		t.Fatalf("ListOperations on prewarmed worker failed: ops=%d err=%v", len(ops), err)
	}
	eval.pool.mu.Lock()
	if len(eval.pool.idle) != 1 || eval.pool.idle[0].cmd.Process.Pid != prewarmedPID {
		eval.pool.mu.Unlock()
		t.Fatalf("expected first request to reuse prewarmed worker PID %d", prewarmedPID)
	}
	eval.pool.mu.Unlock()
}

func TestWarmPreflightStartPrewarmCleanShutdownReapsWorkers(t *testing.T) {
	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable")
	}

	// Short custom IdleTTL proves automatic expiry reaps idle workers cleanly.
	evalTTL := &PythonPreflightEvaluator{
		Executable: pyExec,
		Timeout:    15 * time.Second,
		IdleTTL:    150 * time.Millisecond,
	}
	defer evalTTL.Close()
	if err := evalTTL.Prewarm(context.Background()); err != nil {
		t.Fatalf("Prewarm(short TTL) failed: %v", err)
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		evalTTL.pool.mu.Lock()
		n := len(evalTTL.pool.idle)
		evalTTL.pool.mu.Unlock()
		if n == 0 {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	evalTTL.pool.mu.Lock()
	if len(evalTTL.pool.idle) != 0 {
		evalTTL.pool.mu.Unlock()
		t.Fatalf("expected idle worker to be reaped after short IdleTTL")
	}
	evalTTL.pool.mu.Unlock()

	// StartPrewarm followed immediately by Close() must cancel and reap cleanly with zero leaks.
	evalShutdown := &PythonPreflightEvaluator{
		Executable: pyExec,
		Timeout:    15 * time.Second,
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	evalShutdown.StartPrewarm(ctx)
	evalShutdown.Close()

	evalShutdown.pool.mu.Lock()
	idle := len(evalShutdown.pool.idle)
	active := len(evalShutdown.pool.active)
	prewarming := len(evalShutdown.pool.prewarming)
	evalShutdown.pool.mu.Unlock()
	if idle != 0 || active != 0 || prewarming != 0 {
		t.Fatalf("expected zero leaked workers after StartPrewarm+Close, got idle=%d active=%d prewarming=%d", idle, active, prewarming)
	}
}
