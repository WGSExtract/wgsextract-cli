package jobs

import (
	"context"
	"os"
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
	if !isIdempotentPreflightAction("list_ops") || !isIdempotentPreflightAction("lookup") {
		t.Fatalf("expected read-only actions to be idempotent")
	}
	if isIdempotentPreflightAction("remove_working_copy") || isIdempotentPreflightAction("library_import") {
		t.Fatalf("mutating actions must never be retried after write")
	}
}
