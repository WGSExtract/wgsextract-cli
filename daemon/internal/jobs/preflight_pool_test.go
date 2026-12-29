package jobs

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type manualDeadlineContext struct {
	context.Context
	cancel  context.CancelFunc
	expired atomic.Bool
}

func newManualDeadlineContext() *manualDeadlineContext {
	ctx, cancel := context.WithCancel(context.Background())
	return &manualDeadlineContext{Context: ctx, cancel: cancel}
}

func (c *manualDeadlineContext) Err() error {
	if c.expired.Load() {
		return context.DeadlineExceeded
	}
	return c.Context.Err()
}

func (c *manualDeadlineContext) expire() {
	c.expired.Store(true)
	c.cancel()
}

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
	if err != nil || desc1 == nil || desc1.Op != "tools/list" {
		t.Fatalf("cold DescribeOperation failed: desc=%+v err=%v", desc1, err)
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
	if err != nil || desc2 == nil || !reflect.DeepEqual(desc2, desc1) {
		t.Fatalf("warm DescribeOperation failed: desc=%+v err=%v", desc2, err)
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
	if err != nil || desc3 == nil || !reflect.DeepEqual(desc3, desc1) {
		t.Fatalf("recovery DescribeOperation after idle worker death failed: desc=%+v err=%v", desc3, err)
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

// TestHelperWarmPreflightRecoveryWorker is a deterministic real subprocess helper
// used to test warm preflight worker unexpected exit, EOF, stale idle pool, and
// handshake-timeout race recovery (#2795, #2797, #2798, #2799).
func TestHelperWarmPreflightRecoveryWorker(t *testing.T) {
	if os.Getenv("GO_WANT_HELPER_WARM_PREFLIGHT_RECOVERY") != "1" {
		return
	}
	mode := os.Getenv("HELPER_RECOVERY_MODE")
	counterPath := os.Getenv("HELPER_RECOVERY_COUNTER")

	spawnNum := 0
	if counterPath != "" {
		f, err := os.OpenFile(counterPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err == nil {
			_, _ = f.WriteString("1\n")
			_ = f.Close()
		}
		if raw, err := os.ReadFile(counterPath); err == nil {
			spawnNum = len(strings.Fields(string(raw)))
		}
	}

	switch mode {
	case "eof_after_banner_once":
		fmt.Println(`{"ready":true,"protocol":1}`)
		br := bufio.NewReader(os.Stdin)
		if spawnNum == 1 {
			_, _ = br.ReadBytes('\n')
			os.Exit(0)
		}
		for {
			line, err := br.ReadBytes('\n')
			if len(line) > 0 {
				fmt.Println(`{"ok":true,"data":{"recovered":true}}`)
			}
			if err != nil {
				os.Exit(0)
			}
		}
	case "eof_after_banner_always":
		fmt.Println(`{"ready":true,"protocol":1}`)
		br := bufio.NewReader(os.Stdin)
		_, _ = br.ReadBytes('\n')
		os.Exit(0)
	case "eof_first_two_spawns":
		fmt.Println(`{"ready":true,"protocol":1}`)
		br := bufio.NewReader(os.Stdin)
		if spawnNum <= 2 {
			_, _ = br.ReadBytes('\n')
			os.Exit(0)
		}
		for {
			line, err := br.ReadBytes('\n')
			if len(line) > 0 {
				fmt.Println(`{"ok":true,"data":{"recovered":true}}`)
			}
			if err != nil {
				os.Exit(0)
			}
		}
	case "block_and_signal":
		fmt.Println(`{"ready":true,"protocol":1}`)
		br := bufio.NewReader(os.Stdin)
		_, _ = br.ReadBytes('\n')
		if addr := os.Getenv("HELPER_RECOVERY_SIGNAL_ADDR"); addr != "" {
			if c, err := net.DialTimeout("tcp", addr, 2*time.Second); err == nil {
				_ = c.Close()
			}
		}
		_, _ = io.Copy(io.Discard, br)
		os.Exit(0)
	}

	// Default / healthy path.
	fmt.Println(`{"ready":true,"protocol":1}`)
	br := bufio.NewReader(os.Stdin)
	for {
		line, err := br.ReadBytes('\n')
		if len(line) > 0 {
			fmt.Println(`{"ok":true,"data":{"recovered":true}}`)
		}
		if err != nil {
			os.Exit(0)
		}
	}
}

func TestWarmPreflightPoolRecoversFromUnexpectedExitAndHandshakeRace(t *testing.T) {
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	baseArgs := []string{"-test.run=^TestHelperWarmPreflightRecoveryWorker$", "--"}
	payload := []byte(`{"action":"prepare"}` + "\n")

	makeEnv := func(mode, counterPath string, extra ...string) []string {
		env := append(os.Environ(),
			"GO_WANT_HELPER_WARM_PREFLIGHT_RECOVERY=1",
			"HELPER_RECOVERY_MODE="+mode,
			"HELPER_RECOVERY_COUNTER="+counterPath,
		)
		return append(env, extra...)
	}

	t.Run("fresh-worker-eof-after-banner-retries-once", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_after_banner_once", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		raw, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "prepare", payload, 4096)
		if ierr != nil {
			t.Fatalf("expected transparent retry after fresh worker EOF, got err: %v", ierr)
		}
		if string(raw) != `{"recovered":true}` {
			t.Fatalf("unexpected response: %s", raw)
		}
		if got := readCounterFile(t, counter); got != 2 {
			t.Fatalf("spawn count = %d, want 2 (1 failed + 1 retry)", got)
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 1 || active != 0 {
			t.Fatalf("expected 1 healthy idle worker and 0 active, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("multiple-stale-idle-workers-retries-on-fresh-worker", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_first_two_spawns", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		serveArgs := append(append([]string(nil), baseArgs...), "--serve")
		key := warmWorkerKey(exe, serveArgs, "", env)
		for range warmPreflightMaxIdle {
			w, serr := eval.spawnWarmPreflightWorker(context.Background(), exe, serveArgs, "", env, key)
			if serr != nil {
				t.Fatalf("spawnWarmPreflightWorker seed: %v", serr)
			}
			eval.pool.checkin(w)
		}

		raw, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "prepare", payload, 4096)
		if ierr != nil {
			t.Fatalf("expected retry to bypass second stale idle worker and spawn fresh, got err: %v", ierr)
		}
		if string(raw) != `{"recovered":true}` {
			t.Fatalf("unexpected response: %s", raw)
		}
		if got := readCounterFile(t, counter); got != warmPreflightMaxIdle+1 {
			t.Fatalf("spawn count = %d, want %d", got, warmPreflightMaxIdle+1)
		}
	})

	t.Run("handshake-timeout-race-with-ready-banner-recovers-cleanly", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("healthy", counter)
		var hookCalls atomic.Int32
		eval := &PythonPreflightEvaluator{
			Timeout: 15 * time.Second,
			testAfterHandshakeRead: func(abortHandshake func()) {
				if hookCalls.Add(1) == 1 {
					abortHandshake()
				}
			},
		}
		defer eval.Close()

		raw, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "prepare", payload, 4096)
		if ierr != nil {
			t.Fatalf("expected recovery when handshake timer races ready banner, got err: %v", ierr)
		}
		if string(raw) != `{"recovered":true}` {
			t.Fatalf("unexpected response: %s", raw)
		}
		if got := hookCalls.Load(); got != 2 {
			t.Fatalf("handshake hook calls = %d, want 2", got)
		}
		if got := readCounterFile(t, counter); got != 2 {
			t.Fatalf("spawn count = %d, want 2", got)
		}
		serveArgs := append(append([]string(nil), baseArgs...), "--serve")
		key := warmWorkerKey(exe, serveArgs, "", env)
		if eval.pool.isUnsupported(key) {
			t.Fatalf("valid banner during handshake race must not permanently disable warm pool")
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 1 || active != 0 {
			t.Fatalf("expected 1 healthy idle worker and 0 active, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("repeated-handshake-race-falls-back-to-one-shot-without-poisoning-pool", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("healthy", counter)
		var hookCalls atomic.Int32
		eval := &PythonPreflightEvaluator{
			Timeout: 15 * time.Second,
			testAfterHandshakeRead: func(abortHandshake func()) {
				hookCalls.Add(1)
				abortHandshake()
			},
		}
		defer eval.Close()

		_, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "prepare", payload, 4096)
		if !errors.Is(ierr, errWarmFallbackOneShot) {
			t.Fatalf("expected errWarmFallbackOneShot after repeated handshake race, got %v", ierr)
		}
		if got := hookCalls.Load(); got != 2 {
			t.Fatalf("handshake hook calls = %d, want 2", got)
		}
		if got := readCounterFile(t, counter); got != 2 {
			t.Fatalf("spawn count = %d, want 2", got)
		}
		serveArgs := append(append([]string(nil), baseArgs...), "--serve")
		key := warmWorkerKey(exe, serveArgs, "", env)
		if eval.pool.isUnsupported(key) {
			t.Fatalf("repeated handshake race with valid banner must not mark pool unsupported")
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 0 || active != 0 {
			t.Fatalf("expected 0 leaked workers after fallback, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("mutating-action-does-not-retry-after-write", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_after_banner_once", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		mutPayload := []byte(`{"action":"remove_working_copy"}` + "\n")
		_, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "remove_working_copy", mutPayload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Status != http.StatusServiceUnavailable || re.Code != "preflight_unavailable" {
			t.Fatalf("expected 503 preflight_unavailable for mutating action EOF after write, got %v", ierr)
		}
		if got := readCounterFile(t, counter); got != 1 {
			t.Fatalf("mutating action must not retry after write: spawn count = %d, want 1", got)
		}
	})

	t.Run("persistent-eof-is-bounded-to-single-retry", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_after_banner_always", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		_, ierr := eval.invokeWarm(context.Background(), exe, baseArgs, "", env, "prepare", payload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Status != http.StatusServiceUnavailable || re.Code != "preflight_unavailable" {
			t.Fatalf("expected 503 preflight_unavailable after bounded retry, got %v", ierr)
		}
		if got := readCounterFile(t, counter); got != 2 {
			t.Fatalf("spawn count = %d, want 2 (bounded to 1 retry)", got)
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 0 || active != 0 {
			t.Fatalf("expected 0 leaked workers after failure, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("context-cancellation-skips-retry", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		ln, lerr := net.Listen("tcp", "127.0.0.1:0")
		if lerr != nil {
			t.Fatalf("net.Listen: %v", lerr)
		}
		defer func() { _ = ln.Close() }()

		env := makeEnv("block_and_signal", counter, "HELPER_RECOVERY_SIGNAL_ADDR="+ln.Addr().String())
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		go func() {
			if c, err := ln.Accept(); err == nil {
				_ = c.Close()
				cancel()
			}
		}()

		_, ierr := eval.invokeWarm(ctx, exe, baseArgs, "", env, "prepare", payload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Code != "preflight_cancelled" {
			t.Fatalf("expected preflight_cancelled on context cancel, got %v", ierr)
		}
		if got := readCounterFile(t, counter); got != 1 {
			t.Fatalf("cancelled request must not retry: spawn count = %d, want 1", got)
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 0 || active != 0 {
			t.Fatalf("expected 0 leaked workers after cancellation, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("context-cancellation-during-release-discard-skips-retry", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_after_banner_once", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		var discardCalls atomic.Int32
		eval.pool.testOnReleaseDiscard = func() {
			discardCalls.Add(1)
			cancel()
		}

		_, ierr := eval.invokeWarm(ctx, exe, baseArgs, "", env, "prepare", payload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Status != http.StatusServiceUnavailable || re.Code != "preflight_cancelled" {
			t.Fatalf("expected 503 preflight_cancelled when cancelled during releaseDiscard, got %v", ierr)
		}
		if got := discardCalls.Load(); got != 1 {
			t.Fatalf("releaseDiscard hook calls = %d, want 1", got)
		}
		if got := readCounterFile(t, counter); got != 1 {
			t.Fatalf("cancellation during releaseDiscard must not spawn a second worker: spawn count = %d, want 1", got)
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 0 || active != 0 {
			t.Fatalf("expected 0 leaked workers after releaseDiscard cancellation, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("context-deadline-during-release-discard-returns-timeout-without-retry", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("eof_after_banner_once", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		ctx := newManualDeadlineContext()
		defer ctx.cancel()
		var discardCalls atomic.Int32
		eval.pool.testOnReleaseDiscard = func() {
			discardCalls.Add(1)
			ctx.expire()
		}

		_, ierr := eval.invokeWarm(ctx, exe, baseArgs, "", env, "prepare", payload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Status != http.StatusGatewayTimeout || re.Code != "preflight_timeout" {
			t.Fatalf("expected 504 preflight_timeout when deadline expires during releaseDiscard, got %v", ierr)
		}
		if got := discardCalls.Load(); got != 1 {
			t.Fatalf("releaseDiscard hook calls = %d, want 1", got)
		}
		if got := readCounterFile(t, counter); got != 1 {
			t.Fatalf("deadline expiry during releaseDiscard must not spawn a second worker: spawn count = %d, want 1", got)
		}
		eval.pool.mu.Lock()
		idle, active := len(eval.pool.idle), len(eval.pool.active)
		eval.pool.mu.Unlock()
		if idle != 0 || active != 0 {
			t.Fatalf("expected 0 leaked workers after releaseDiscard timeout, got idle=%d active=%d", idle, active)
		}
	})

	t.Run("precancelled-and-expired-context-does-not-spawn-worker", func(t *testing.T) {
		counter := filepath.Join(t.TempDir(), "spawns.txt")
		env := makeEnv("healthy", counter)
		eval := &PythonPreflightEvaluator{Timeout: 10 * time.Second}
		defer eval.Close()

		cancelledCtx, cancel := context.WithCancel(context.Background())
		cancel()
		serveArgs := append(append([]string(nil), baseArgs...), "--serve")
		key := warmWorkerKey(exe, serveArgs, "", env)

		if _, serr := eval.spawnWarmPreflightWorker(cancelledCtx, exe, serveArgs, "", env, key); !errors.Is(serr, context.Canceled) {
			t.Fatalf("expected context.Canceled from spawnWarmPreflightWorker, got %v", serr)
		}
		_, ierr := eval.invokeWarm(cancelledCtx, exe, baseArgs, "", env, "prepare", payload, 4096)
		var re *RequestError
		if !errors.As(ierr, &re) || re.Status != http.StatusServiceUnavailable || re.Code != "preflight_cancelled" {
			t.Fatalf("expected 503 preflight_cancelled for pre-cancelled invokeWarm, got %v", ierr)
		}

		expiredCtx := newManualDeadlineContext()
		expiredCtx.expire()
		if _, serr := eval.spawnWarmPreflightWorker(expiredCtx, exe, serveArgs, "", env, key); !errors.Is(serr, context.DeadlineExceeded) {
			t.Fatalf("expected context.DeadlineExceeded from spawnWarmPreflightWorker, got %v", serr)
		}
		_, ierr = eval.invokeWarm(expiredCtx, exe, baseArgs, "", env, "prepare", payload, 4096)
		if !errors.As(ierr, &re) || re.Status != http.StatusGatewayTimeout || re.Code != "preflight_timeout" {
			t.Fatalf("expected 504 preflight_timeout for pre-expired invokeWarm, got %v", ierr)
		}

		if got := readCounterFile(t, counter); got != 0 {
			t.Fatalf("cancelled/expired context must not spawn any worker: spawn count = %d, want 0", got)
		}
	})
}

func TestSupersededReaperDoesNotReplaceNewTimer(t *testing.T) {
	started, resume, done := make(chan struct{}), make(chan struct{}), make(chan struct{})
	p := &preflightWorkerPool{idleTTL: time.Millisecond, testBeforeReap: func() { close(started); <-resume }, testAfterReap: func() { close(done) }}
	// Only pool bookkeeping is exercised; no process is launched or terminated.
	w := &warmPreflightWorker{key: "test", exited: make(chan struct{}), done: make(chan struct{})}
	release := sync.OnceFunc(func() { close(resume) })
	defer func() {
		release()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("reaper cleanup did not finish")
		}
		p.mu.Lock()
		if p.reaper != nil {
			p.reaper.Stop()
		}
		p.mu.Unlock()
	}()
	p.checkin(w)
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("reaper did not start")
	}
	p.setIdleTTL(time.Hour)
	got, _ := p.checkout("test")
	if got != w {
		t.Fatal("checkout lost idle worker")
	}
	p.checkin(w)
	p.mu.Lock()
	current := p.reaper
	p.mu.Unlock()
	release()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("reaper did not finish")
	}
	p.mu.Lock()
	unchanged := p.reaper == current
	p.mu.Unlock()
	if !unchanged {
		current.Stop()
		t.Fatal("superseded callback replaced newer timer")
	}
}
