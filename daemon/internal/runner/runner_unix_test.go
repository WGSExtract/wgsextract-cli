//go:build !windows

package runner

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/opener"
)

func TestProcessManagerStreamingBoundedAndTimeout(t *testing.T) {
	pm := NewProcessManager(ProcessManagerOptions{
		MaxOutputBytes:   16,
		MaxErrorBytes:    16,
		TerminationGrace: 200 * time.Millisecond,
	})

	var (
		mu       sync.Mutex
		streamed strings.Builder
	)
	res, err := pm.Run(context.Background(), "/bin/sh", []string{"-c", "printf '0123456789abcdefghij'; printf 'err-stream' >&2"}, RunOptions{
		OnStdout: func(text string) {
			mu.Lock()
			streamed.WriteString(text)
			mu.Unlock()
		},
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode == nil || *res.ExitCode != 0 {
		t.Fatalf("expected exit 0, got %+v", res)
	}
	if !res.StdoutTruncated || res.Stdout != "456789abcdefghij" {
		t.Fatalf("expected bounded 16-byte tail, got truncated=%v stdout=%q", res.StdoutTruncated, res.Stdout)
	}
	mu.Lock()
	gotStreamed := streamed.String()
	mu.Unlock()
	if gotStreamed != "0123456789abcdefghij" {
		t.Fatalf("expected full live stdout stream, got %q", gotStreamed)
	}
	if res.Stderr != "err-stream" {
		t.Fatalf("expected stderr %q, got %q", "err-stream", res.Stderr)
	}

	// Timeout enforcement.
	_, err = pm.Run(context.Background(), "/bin/sh", []string{"-c", "sleep 30"}, RunOptions{
		Timeout: 150 * time.Millisecond,
	})
	if !errors.Is(err, ErrProcessTimedOut) {
		t.Fatalf("expected ErrProcessTimedOut, got %v", err)
	}
}

func TestProcessManagerTreeKillLeavesDetachedOpenerAlive(t *testing.T) {
	pm := NewProcessManager(ProcessManagerOptions{
		TerminationGrace: 200 * time.Millisecond,
	})
	dir := t.TempDir()
	childPidFile := filepath.Join(dir, "grandchild.pid")
	detachedPidFile := filepath.Join(dir, "detached.pid")

	// Start a detached process via daemon/internal/opener strictly OUTSIDE ProcessManager.
	err := opener.Launch(context.Background(), opener.Command{
		Executable: "/bin/sh",
		Args:       []string{"-c", fmt.Sprintf("echo $$ > %q; sleep 30", detachedPidFile)},
	}, opener.Options{
		ImmediateFailureWindow: 150 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("opener.Launch failed: %v", err)
	}
	detachedPID := waitForPIDFile(t, detachedPidFile)
	defer func() {
		_ = SafeKillProcessGroup(detachedPID, syscall.SIGKILL)
		_ = SafeKillPID(detachedPID, syscall.SIGKILL)
	}()

	// Start a tracked child that spawns a grandchild ignoring SIGTERM so SIGKILL escalation is exercised too.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	handle, err := pm.Start(ctx, "/bin/sh", []string{
		"-c",
		fmt.Sprintf("sh -c 'trap \"\" TERM; echo $$ > %q; sleep 30' & wait", childPidFile),
	}, RunOptions{})
	if err != nil {
		t.Fatalf("pm.Start failed: %v", err)
	}

	grandchildPID := waitForPIDFile(t, childPidFile)
	if pm.ActiveCount() != 1 {
		t.Fatalf("expected 1 active tracked process, got %d", pm.ActiveCount())
	}

	// Terminate all tracked processes via TerminateAll (shutdown path).
	if err := pm.TerminateAll(context.Background()); err != nil {
		t.Fatalf("TerminateAll error: %v", err)
	}
	<-handle.Exited()

	// Grandchild in the tracked process group MUST be dead.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if err := syscall.Kill(grandchildPID, 0); errors.Is(err, syscall.ESRCH) {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := syscall.Kill(grandchildPID, 0); !errors.Is(err, syscall.ESRCH) {
		t.Fatalf("expected grandchild PID %d to be dead after TerminateAll, kill(0) err=%v", grandchildPID, err)
	}

	// Detached opener process MUST still be alive!
	if err := syscall.Kill(detachedPID, 0); err != nil {
		t.Fatalf("expected detached opener PID %d to stay alive outside ProcessManager kill list, got err=%v", detachedPID, err)
	}
}

func TestActionRunnerResultDocumentAndClassicDataSourceTransform(t *testing.T) {
	pm := NewProcessManager(ProcessManagerOptions{TerminationGrace: 200 * time.Millisecond})
	bundleRoot := t.TempDir()
	scriptsDir := filepath.Join(bundleRoot, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// Script 1: emits a wgsextract.result/1 document to --result-file and streams stdout/stderr.
	actionScript := filepath.Join(scriptsDir, "run-wgsextract.sh")
	scriptBody := `#!/bin/sh
echo "running $1"
echo "note on stderr" >&2
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--result-file" ]; then
    out="$2"
    shift 2
    continue
  fi
  shift
done
if [ -n "$out" ]; then
  printf '{"schema":"wgsextract.result/1","status":"ok","command":"demo","exit_code":0,"outputs":[{"path":"/tmp/out.txt","role":"report","kind":"text","exists":true}]}\n' > "$out"
fi
`
	if err := os.WriteFile(actionScript, []byte(scriptBody), 0o755); err != nil {
		t.Fatal(err)
	}

	var events []ActionEvent
	res, err := RunAction(context.Background(), ActionSpec{
		ID: "demo",
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"{{sample}}"},
		},
	}, CommandContext{
		FieldValues: map[string]any{"sample": "NA12878"},
	}, bundleRoot, pm, func(ev ActionEvent) {
		events = append(events, ev)
	}, ActionOptions{
		ResultSpec: &ResultDocumentSpec{
			Format:      ResultDocumentFormatV1,
			Executables: []string{"{{bundleRoot}}/scripts/run-wgsextract.sh"},
			Arguments:   []string{"--result-file", ResultDocumentPathPlaceholder},
		},
		ValidatePlaceholders: true,
	})
	if err != nil {
		t.Fatalf("RunAction failed: %v", err)
	}
	if res.ResultDocument == nil || res.ResultDocument.Status != "ok" || len(res.ResultDocument.Outputs) != 1 {
		t.Fatalf("expected parsed resultDocument, got %+v", res.ResultDocument)
	}
	if len(events) < 3 || events[0].Type != "start" || events[len(events)-1].Type != "complete" {
		t.Fatalf("unexpected action events: %+v", events)
	}

	// Online-only input check rejects BEFORE running command.
	fakeInput := filepath.Join(bundleRoot, "cloud.bam")
	if err := os.WriteFile(fakeInput, []byte("placeholder"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, err = RunAction(context.Background(), ActionSpec{
		ID: "online-check",
		Command: &CommandSpec{
			Executable: "{{bundleRoot}}/scripts/run-wgsextract.sh",
			Arguments:  []string{"{{bam_file}}"},
		},
	}, CommandContext{
		FieldValues: map[string]any{"bam_file": fakeInput},
	}, bundleRoot, pm, nil, ActionOptions{
		RejectOnlineOnlyInputs: true,
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			return true, nil
		},
	})
	if !errors.Is(err, ErrOnlineOnlyInput) {
		t.Fatalf("expected ErrOnlineOnlyInput, got %v", err)
	}

	// Script 2: DataSource piped directly through daemon/internal/classic transforms/tools.mjs -> items.
	dsScript := filepath.Join(scriptsDir, "deps-list.sh")
	dsBody := `#!/bin/sh
cat <<'EOF'
{
  "details": {
    "tools": [
      {"name": "samtools", "group": "mandatory", "status": "installed", "version": "1.20", "path": "/usr/bin/samtools", "used_by": ["bam info"]},
      {"name": "bcftools", "group": "optional", "status": "missing", "version": "", "path": "", "can_install": true, "used_by": ["vcf"]}
    ]
  }
}
EOF
`
	if err := os.WriteFile(dsScript, []byte(dsBody), 0o755); err != nil {
		t.Fatal(err)
	}
	payload, err := RunDataSource(context.Background(), &DataSourceSpec{
		Path: "scripts/deps-list.sh",
		Transform: &DataSourceTransformSpec{
			Module: "transforms/tools.mjs",
			Export: "items",
		},
	}, CommandContext{}, bundleRoot, pm, DataSourceOptions{})
	if err != nil {
		t.Fatalf("RunDataSource with classic transform failed: %v", err)
	}
	items, ok := payload["items"].([]map[string]any)
	if !ok || len(items) != 2 {
		t.Fatalf("expected 2 transformed tool items, got %#v", payload)
	}

	// DataSource failing with missing runtime message produces setup-required diagnostic.
	failScript := filepath.Join(scriptsDir, "missing-rt.sh")
	if err := os.WriteFile(failScript, []byte("#!/bin/sh\necho 'WGS Extract runtime is not installed at /opt/wgs' >&2\nexit 127\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	_, err = RunDataSource(context.Background(), &DataSourceSpec{Path: "scripts/missing-rt.sh"}, CommandContext{}, bundleRoot, pm, DataSourceOptions{})
	var dsErr *DataSourceProcessError
	if !errors.As(err, &dsErr) || dsErr.Diagnostic.Code != "setup-required" {
		t.Fatalf("expected DataSourceProcessError with code setup-required, got %v", err)
	}
}

func TestSetupRunnerStepsOptionalWarningAndLock(t *testing.T) {
	pm := NewProcessManager(ProcessManagerOptions{})
	bundleRoot := t.TempDir()
	scriptsDir := filepath.Join(bundleRoot, "scripts")
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(scriptsDir, "ok.sh"), []byte("#!/bin/sh\necho ok-step\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(scriptsDir, "warn.sh"), []byte("#!/bin/sh\necho warn-step >&2\nexit 1\n"), 0o755); err != nil {
		t.Fatal(err)
	}

	locker := NewSetupLocker()
	manifest := &BundleManifest{
		ID: "wgs-extract",
		Setup: &SetupSection{
			Steps: []SetupStep{
				{ID: "step-ok", Kind: "setupScript", Label: "OK", Value: "scripts/ok.sh"},
				{ID: "step-warn", Kind: "setupScript", Label: "Warn", Value: "scripts/warn.sh", Optional: true},
			},
		},
	}

	var eventTypes []string
	summary, err := RunSetup(context.Background(), manifest, bundleRoot, pm, func(ev SetupEvent) {
		eventTypes = append(eventTypes, ev.Type)
	}, SetupRunOptions{Locker: locker})
	if err != nil {
		t.Fatalf("RunSetup failed: %v", err)
	}
	if summary.Status != "warning" || len(summary.Results) != 2 {
		t.Fatalf("expected warning summary with 2 results, got %+v", summary)
	}
	if summary.Results[0].Status != "ok" || summary.Results[1].Status != "warning" {
		t.Fatalf("unexpected step statuses: %+v", summary.Results)
	}
	if len(eventTypes) == 0 || eventTypes[len(eventTypes)-1] != "complete" {
		t.Fatalf("expected complete event at end, got %v", eventTypes)
	}

	// Verify per-workspace setup lock rejects concurrent setup on same bundleRoot.
	err = locker.WithLock(bundleRoot, func() error {
		return locker.WithLock(bundleRoot, func() error { return nil })
	})
	if !errors.Is(err, ErrSetupAlreadyRunning) {
		t.Fatalf("expected ErrSetupAlreadyRunning, got %v", err)
	}
}

func waitForPIDFile(t *testing.T, p string) int {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		raw, err := os.ReadFile(p)
		if err == nil {
			if pid, err := strconv.Atoi(strings.TrimSpace(string(raw))); err == nil && pid > 0 {
				return pid
			}
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for PID file %s", p)
	return 0
}

func TestRuntimeDiscoveryCancelsWrapperTree(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "python3")
	childFile := filepath.Join(dir, "child")
	if err := os.WriteFile(path, []byte("#!/bin/sh\n/bin/sleep 10 &\necho $! > '"+childFile+"'\nwait\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := NewProcessManager(ProcessManagerOptions{}).Start(ctx, "python3", nil, RunOptions{})
		done <- err
	}()
	pid := waitForPIDFile(t, childFile)
	cancel()
	if err := <-done; !errors.Is(err, ErrProcessCancelled) {
		t.Fatalf("cancelled discovery error = %v", err)
	}
	if ProbeDirectChildLiveness(pid) != ChildLivenessExited {
		t.Fatalf("wrapper child %d survived probe cancellation", pid)
	}
}

func TestDataSourceRejectsTruncatedStdout(t *testing.T) {
	root := t.TempDir()
	body := "#!/bin/sh\nprintf diagnostic\ndd if=/dev/zero bs=1048576 count=17 2>/dev/null | tr '\\000' ' '\nprintf '{}'\n"
	if err := os.WriteFile(filepath.Join(root, "source.sh"), []byte(body), 0700); err != nil {
		t.Fatal(err)
	}
	_, err := RunDataSource(t.Context(), &DataSourceSpec{Path: "source.sh"}, CommandContext{}, root, NewProcessManager(ProcessManagerOptions{}), DataSourceOptions{})
	if err == nil || !strings.Contains(err.Error(), "truncated") {
		t.Fatalf("wanted truncated stdout error, got %v", err)
	}
}

func TestProcessManagerExitDrainDoesNotTimeOut(t *testing.T) {
	fifo := filepath.Join(t.TempDir(), "drain")
	if err := syscall.Mkfifo(fifo, 0600); err != nil {
		t.Fatal(err)
	}
	writer, err := os.OpenFile(fifo, os.O_RDWR, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	const timeout = 5 * time.Second
	pm := NewProcessManager(ProcessManagerOptions{ExitDrain: 10 * time.Second})
	handle, err := pm.Start(t.Context(), "/bin/sh", []string{"-c", `cat "$1" &`, "sh", fifo}, RunOptions{Timeout: timeout})
	if err != nil {
		t.Fatal(err)
	}
	// Start installed its timer before returning, so this bounds its deadline.
	deadline := time.Now().Add(timeout)
	t.Cleanup(func() { _ = TerminateProcessTree(context.Background(), handle.PID(), 0) })
	select {
	case <-handle.Exited():
	case <-time.After(10 * time.Second):
		t.Fatal("direct child was not reaped")
	}
	// Keep the descendant's output pipe open past the original deadline, after
	// confirming the direct child was reaped. Startup has a generous 5s budget.
	time.Sleep(time.Until(deadline))
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	res, err := handle.Wait()
	if err != nil || res.ExitCode == nil || *res.ExitCode != 0 {
		t.Fatalf("exited child reported as timeout: %+v %v", res, err)
	}
}

func TestCopyPathRecursiveRejectsFIFO(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "fifo")
	if err := syscall.Mkfifo(path, 0600); err != nil {
		t.Fatal(err)
	}
	// Open both ends so the broken copier returns rather than hanging the test.
	fd, err := syscall.Open(path, syscall.O_RDWR|syscall.O_NONBLOCK, 0)
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- copyPathRecursive(path, filepath.Join(root, "copy")) }()
	select {
	case err := <-done:
		syscall.Close(fd)
		if err == nil {
			t.Fatal("copied FIFO")
		}
	case <-time.After(3 * time.Second):
		syscall.Close(fd)
		<-done
		t.Fatal("FIFO reached blocking copy path")
	}
}

func TestProcessManagerTerminationAttemptKeepsItsError(t *testing.T) {
	var calls atomic.Int32
	var retried atomic.Bool
	var handle *ProcessHandle
	retryResult := make(chan error, 1)
	pm := NewProcessManager(ProcessManagerOptions{
		TerminateTree: func(ctx context.Context, pid int, grace time.Duration) error {
			if calls.Add(1) == 1 {
				<-ctx.Done()
				return ctx.Err()
			}
			return TerminateProcessTree(ctx, pid, grace)
		},
		IsTreeAlive: func(pid int) bool {
			if retried.CompareAndSwap(false, true) {
				// The first attempt has failed, but its waiter has not received its result.
				retryResult <- handle.Terminate(context.Background())
			}
			return IsProcessGroupAlive(pid)
		},
	})
	var err error
	handle, err = pm.Start(context.Background(), "/bin/sh", []string{"-c", "sleep 0.1; sleep 20 &"}, RunOptions{})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = TerminateProcessTree(context.Background(), handle.PID(), 0) })
	err = handle.Terminate(context.Background())
	if err == nil {
		t.Fatal("failed attempt returned retry success")
	}
	if retryErr := <-retryResult; retryErr != nil {
		t.Fatalf("retry failed: %v", retryErr)
	}
}
