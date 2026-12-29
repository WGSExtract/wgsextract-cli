package jobs

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/testruntime"
)

func findRepoPython(t *testing.T) string {
	t.Helper()
	candidates := []string{
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "bin", "python"),
		filepath.Join("..", "..", "..", ".pixi", "envs", "default", "python.exe"),
		"python3",
	}
	for _, cand := range candidates {
		abs := cand
		if cand == "python3" || cand == "python" {
			other := "python"
			if cand == "python" {
				other = "python3"
			}
			found, err := testruntime.Python(t, cand, other)
			if err != nil {
				continue
			}
			abs = found
		}
		if strings.Contains(cand, string(filepath.Separator)) {
			var err error
			abs, err = filepath.Abs(cand)
			if err != nil {
				continue
			}
			if _, err := os.Stat(abs); err != nil {
				continue
			}
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		cmd := exec.CommandContext(ctx, abs, "-c", "import wgsextract_cli.server.worker")
		err := cmd.Run()
		cancel()
		if err == nil {
			return abs
		}
	}
	return ""
}

// P0-1: Verify absent/empty WorkspaceLease encodes as JSON null (never "") and real
// WorkspaceLease markers are acquired, held across queueing+execution, and released on finish.
func TestWorkspaceLeaseNullEncodingAndLifecycle(t *testing.T) {
	t.Parallel()
	// 1. Nil and empty-string WorkspaceLease MUST marshal as JSON null, never "".
	empty := ""
	for name, leasePtr := range map[string]*string{"nil": nil, "empty": &empty} {
		line, err := (WorkerRequest{Op: "tools/list", WorkspaceLease: leasePtr}).MarshalLine()
		if err != nil {
			t.Fatalf("%s MarshalLine: %v", name, err)
		}
		if !strings.Contains(string(line), `"workspace_lease":null`) {
			t.Fatalf("%s expected workspace_lease:null in %s", name, string(line))
		}
		if strings.Contains(string(line), `"workspace_lease":""`) {
			t.Fatalf("%s must never encode empty string workspace_lease: %s", name, string(line))
		}
	}

	// 2. Non-existent desktop data dir returns empty lease without creating the desktop data dir.
	missingParent := filepath.Join(t.TempDir(), "does-not-exist-gui")
	emptyLease, err := HoldWorkspaceInDir(missingParent)
	if err != nil {
		t.Fatalf("HoldWorkspaceInDir(missing): %v", err)
	}
	if emptyLease.Name() != "" || emptyLease.NamePtr() != nil {
		t.Fatalf("expected empty lease when desktop data dir absent, got %q", emptyLease.Name())
	}
	if _, statErr := os.Stat(missingParent); !os.IsNotExist(statErr) {
		t.Fatalf("HoldWorkspaceInDir must not create missing desktop data dir, stat err=%v", statErr)
	}
	emptyLease.Release()

	// 3. Existing desktop data dir publishes use-<pid>-<uuid>, blocks on alive move-*, cleans stale move-*,
	// holds through queueing + execution in Manager, and removes marker on finish.
	desktopDir := t.TempDir()
	activityDir := filepath.Join(desktopDir, "workspace-activity")
	if err := os.MkdirAll(activityDir, 0o700); err != nil {
		t.Fatal(err)
	}

	// Alive move-* marker (using our own live PID) MUST refuse with 409 workspace_moving.
	aliveMove := filepath.Join(activityDir, fmt.Sprintf("move-%d-11111111-1111-4111-8111-111111111111", os.Getpid()))
	if err := os.WriteFile(aliveMove, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := HoldWorkspaceInDir(desktopDir); err == nil {
		t.Fatal("expected HoldWorkspaceInDir to fail while alive move-* marker exists")
	} else {
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Status != http.StatusConflict || reqErr.Code != "workspace_moving" {
			t.Fatalf("expected 409 workspace_moving, got %v", err)
		}
	}
	// Verify no leaked use-* marker remained after refusal.
	entries, _ := os.ReadDir(activityDir)
	if len(entries) != 1 || entries[0].Name() != filepath.Base(aliveMove) {
		t.Fatalf("expected only move marker after refusal, got %d entries", len(entries))
	}
	_ = os.Remove(aliveMove)

	// Stale dead-PID move-* marker is cleaned up and does not block acquisition.
	staleMove := filepath.Join(activityDir, "move-999999999-22222222-2222-4222-8222-222222222222")
	if err := os.WriteFile(staleMove, nil, 0o600); err != nil {
		t.Fatal(err)
	}

	started := make(chan WorkerRequest, 1)
	release := make(chan struct{})
	spawner := &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, req WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				started <- req
				<-release
				fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
				return 0, ""
			})
		},
	}

	serverActDir := filepath.Join(t.TempDir(), "server-activity")
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:          t.TempDir(),
		Allowed:           []string{},
		Spawner:           spawner,
		DesktopDataDir:    desktopDir,
		ServerActivityDir: serverActDir,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	snap, err := mgr.Submit(SubmitRequest{
		Op:     "tools/list",
		Kind:   KindQuery,
		Params: map[string]any{},
	})
	if err != nil {
		t.Fatalf("Submit: %v", err)
	}

	var gotReq WorkerRequest
	select {
	case gotReq = <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for worker start")
	}

	if gotReq.WorkspaceLease == nil || !strings.HasPrefix(*gotReq.WorkspaceLease, fmt.Sprintf("use-%d-", os.Getpid())) {
		t.Fatalf("expected real use-<pid>-<uuid> workspace lease, got %v", gotReq.WorkspaceLease)
	}
	// Verify both workspace-activity and server-activity markers exist while job is running!
	if _, err := os.Stat(filepath.Join(activityDir, *gotReq.WorkspaceLease)); err != nil {
		t.Fatalf("expected workspace lease marker to exist while running: %v", err)
	}
	if _, err := os.Stat(staleMove); !os.IsNotExist(err) {
		t.Fatalf("expected stale dead-PID move marker cleaned up")
	}
	admEntries, err := os.ReadDir(serverActDir)
	if err != nil || len(admEntries) != 1 || !strings.HasPrefix(admEntries[0].Name(), fmt.Sprintf("job-%d-", os.Getpid())) {
		t.Fatalf("expected active job-<pid>-<start>-<hex> server-activity lease while running, got %v (err=%v)", admEntries, err)
	}

	close(release)
	finalSnap, err := mgr.Wait(context.Background(), snap.ID(), 5*time.Second)
	if err != nil || finalSnap.Status() != StatusSucceeded {
		t.Fatalf("Wait failed: snap=%+v err=%v", finalSnap, err)
	}

	// Wait briefly for post-persistFinished lease release.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		_, wsErr := os.Stat(filepath.Join(activityDir, *gotReq.WorkspaceLease))
		admLeft, _ := os.ReadDir(serverActDir)
		if os.IsNotExist(wsErr) && len(admLeft) == 0 {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("expected workspace and admission leases to be released after completion")
}

// P1-4: Verify cross-server job-admission interlock rejects ordinary jobs while another server holds
// an active exclusive remove-* lease, and guarded removal/receipt ops are rejected in native mode.
func TestSharedJobAdmissionInterlockAndGuardedOpsBlocked(t *testing.T) {
	t.Parallel()
	serverActDir := filepath.Join(t.TempDir(), "server-activity")
	exclLease, err := AcquireJobAdmissionInDir(serverActDir, true)
	if err != nil {
		t.Fatalf("AcquireJobAdmissionInDir(exclusive): %v", err)
	}
	defer exclLease.Release()
	if !strings.HasPrefix(exclLease.Name(), fmt.Sprintf("remove-%d-", os.Getpid())) {
		t.Fatalf("unexpected exclusive lease name: %q", exclLease.Name())
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir:          t.TempDir(),
		Allowed:           []string{},
		DesktopDataDir:    filepath.Join(t.TempDir(), "no-gui"),
		ServerActivityDir: serverActDir,
		Spawner: &fakeSpawner{
			handler: func(spec WorkerLaunchSpec) *fakeWorker {
				return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
					fmt.Fprintln(stdout, `{"event":"result","result":{"status":"ok","exit_code":0}}`)
					return 0, ""
				})
			},
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer mgr.Close(context.Background())

	// While exclusive remove-* lease is held, ordinary job submission MUST fail with 409 in_use.
	if _, err := mgr.Submit(SubmitRequest{Op: "tools/list", Kind: KindQuery}); err == nil {
		t.Fatal("expected Submit to fail with 409 in_use while exclusive remove-* lease is active")
	} else {
		var reqErr *RequestError
		if !errors.As(err, &reqErr) || reqErr.Status != http.StatusConflict || reqErr.Code != "in_use" {
			t.Fatalf("expected 409 in_use, got %v", err)
		}
	}

	// Releasing exclusive lease allows ordinary jobs again.
	exclLease.Release()
	snap, err := mgr.Submit(SubmitRequest{Op: "tools/list", Kind: KindQuery})
	if err != nil {
		t.Fatalf("expected Submit to succeed after exclusive lease released, got: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), snap.ID(), 3*time.Second); err != nil {
		t.Fatalf("Wait: %v", err)
	}

	// Guarded removal & conversion-receipt ops enforce session receipts, confirmation, and exclusive removal.
	if _, err := ValidateSubmissionAdmission(
		&PreparedSubmission{Op: ReferenceRemovalOp, Kind: KindJob, Params: map[string]any{}, Deletes: true},
		PreflightContext{Allowed: nil, AllowDestructive: false, AllowReferenceRemoval: true},
		false,
		"",
	); err == nil {
		t.Fatalf("expected ref/remove without expected token to fail when AllowDestructive=false")
	} else {
		var vreq *RequestError
		if !errors.As(err, &vreq) || vreq.Status != http.StatusBadRequest || vreq.Code != "usage" {
			t.Fatalf("expected 400 usage for ref/remove without expected token, got %v", err)
		}
	}
	if _, err := ValidateSubmissionAdmission(
		&PreparedSubmission{Op: ReferenceRemovalOp, Kind: KindJob, Params: map[string]any{"expected": "tok123"}, Deletes: true},
		PreflightContext{Allowed: nil, AllowDestructive: false, AllowReferenceRemoval: true},
		false,
		"",
	); err != nil {
		t.Fatalf("expected ref/remove with AllowReferenceRemoval+expected to pass, got %v", err)
	}
	if _, err := mgr.Submit(SubmitRequest{Op: VerifyConversionOp, Kind: KindJob, Params: map[string]any{"conversion_job_id": "missing"}}); err == nil {
		t.Fatalf("expected bam/verify-conversion without session receipt to fail")
	} else {
		var sreq *RequestError
		if !errors.As(err, &sreq) || sreq.Status != http.StatusConflict || sreq.Code != "conversion_required" {
			t.Fatalf("expected 409 conversion_required, got %v", err)
		}
	}
	if _, err := mgr.Submit(SubmitRequest{Op: RemoveSourceOp, Kind: KindJob, Params: map[string]any{"verification_job_id": "missing", "confirmed": false}}); err == nil {
		t.Fatalf("expected bam/remove-source with confirmed=false to fail")
	} else {
		var sreq *RequestError
		if !errors.As(err, &sreq) || sreq.Status != http.StatusBadRequest || sreq.Code != "confirmation_required" {
			t.Fatalf("expected 400 confirmation_required, got %v", err)
		}
	}
}

// P1-7: Verify network and device roots are rejected lexically before touching the filesystem.
func TestValidateAllowedRootsRejectsNetworkAndDevicePathsLexically(t *testing.T) {
	t.Parallel()
	badRoots := []string{
		`\\server\share`,
		`//server/share`,
		`\/server\share`,
		`/\server/share`,
		`\\?\C:\Windows`,
		`\\.\PhysicalDrive0`,
		`\??\C:\Temp`,
		`/??/C:/Temp`,
		"/tmp/bad\x00root",
	}
	for _, root := range badRoots {
		if err := ValidateAllowedRoots([]string{root}); err == nil {
			t.Fatalf("expected ValidateAllowedRoots to reject %q", root)
		}
		if _, err := NewManager(testManagerOptions(t, ManagerOptions{
			StateDir: t.TempDir(),
			Allowed:  []string{root},
		})); err == nil {
			t.Fatalf("expected NewManager to reject network/device allowed root %q", root)
		}
	}
	if err := ValidateAllowedRoots([]string{t.TempDir()}); err != nil {
		t.Fatalf("expected local root to pass ValidateAllowedRoots: %v", err)
	}
}

// P1-8: Verify unrestricted paths (Allowed == nil) keep destructive-operation authorization independent.
func TestUnrestrictedPathsStillEnforceDestructiveAuthorization(t *testing.T) {
	t.Parallel()
	sub := &PreparedSubmission{
		Op:      "data/remove",
		Kind:    KindJob,
		Params:  map[string]any{"dataset": "vep"},
		Deletes: true,
	}
	// Allowed == nil, AllowDestructive == false -> MUST reject with 403 destructive!
	_, err := ValidateSubmissionAdmission(sub, PreflightContext{
		Allowed:          nil,
		AllowDestructive: false,
	}, false, "")
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Status != http.StatusForbidden || reqErr.Code != "destructive" {
		t.Fatalf("expected 403 destructive with Allowed=nil and AllowDestructive=false, got %v", err)
	}

	// Allowed == nil, AllowDestructive == true -> allowed!
	if _, err := ValidateSubmissionAdmission(sub, PreflightContext{
		Allowed:          nil,
		AllowDestructive: true,
	}, false, ""); err != nil {
		t.Fatalf("expected destructive op admitted when AllowDestructive=true, got %v", err)
	}

	// Also verify real Python preflight bridge enforces destructive auth when Allowed == nil.
	pyExec := findRepoPython(t)
	if pyExec == "" {
		t.Skip("repo Python environment unavailable; skipping real bridge destructive check")
	}
	eval := &PythonPreflightEvaluator{Executable: pyExec}
	_, pyErr := eval.PrepareSubmission(context.Background(), PrepareRequest{
		Op:     "ref/remove",
		Params: map[string]any{"genome": "hs38"},
		Context: PreflightContext{
			Allowed:          nil,
			AllowDestructive: false,
		},
	})
	var pyReqErr *RequestError
	if !errors.As(pyErr, &pyReqErr) || pyReqErr.Status != http.StatusForbidden || pyReqErr.Code != "destructive" {
		t.Fatalf("Python bridge with Allowed=nil and AllowDestructive=false: expected 403 destructive, got %v", pyErr)
	}
}

// P1-6: Verify LimitPreflightEvaluator enforces a shared non-blocking concurrency bound with 429 busy.
func TestLimitPreflightEvaluatorEnforcesSharedConcurrencyBound(t *testing.T) {
	t.Parallel()
	entered := make(chan struct{}, 2)
	release := make(chan struct{})
	inner := &blockingStubPreflight{entered: entered, release: release}
	limited := LimitPreflightEvaluator(inner, 1)

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		_, _ = limited.ListOperations(context.Background(), PreflightContext{Allowed: []string{}})
	}()
	<-entered

	// Second concurrent call (even on a different method like Estimate or ListLookups) MUST fail with 429 busy.
	_, err := limited.Estimate(context.Background(), EstimateRequest{Op: "tools/list", Params: map[string]any{}})
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Status != http.StatusTooManyRequests || reqErr.Code != "busy" {
		t.Fatalf("expected 429 busy when preflight semaphore saturated, got %v", err)
	}
	if le, ok := limited.(LookupEvaluator); !ok {
		t.Fatal("expected LimitPreflightEvaluator to preserve LookupEvaluator interface")
	} else {
		_, lerr := le.ListLookups(context.Background(), PreflightContext{Allowed: []string{}})
		var lreq *RequestError
		if !errors.As(lerr, &lreq) || lreq.Status != http.StatusTooManyRequests || lreq.Code != "busy" {
			t.Fatalf("expected 429 busy on ListLookups when semaphore saturated, got %v", lerr)
		}
	}

	close(release)
	wg.Wait()

	// After slot released, call succeeds cleanly.
	if _, err := limited.ListOperations(context.Background(), PreflightContext{Allowed: []string{}}); err != nil {
		t.Fatalf("expected call to succeed after slot released: %v", err)
	}
}

type blockingStubPreflight struct {
	entered chan struct{}
	release chan struct{}
}

func (b *blockingStubPreflight) ListOperations(context.Context, PreflightContext) ([]OperationSpec, error) {
	select {
	case b.entered <- struct{}{}:
	default:
	}
	<-b.release
	return []OperationSpec{}, nil
}

func (b *blockingStubPreflight) DescribeOperation(context.Context, string, PreflightContext) (*OperationDescription, error) {
	return &OperationDescription{Kind: KindQuery, Certification: "Tested", Params: map[string]any{}}, nil
}

func (b *blockingStubPreflight) Estimate(context.Context, EstimateRequest) (*Estimate, error) {
	return &Estimate{Ready: true, Params: map[string]any{}, Diagnostics: []Diagnostic{}, Steps: []string{}, Unknown: []string{}, Uncertainty: []string{}}, nil
}

func (b *blockingStubPreflight) PrepareSubmission(context.Context, PrepareRequest) (*PreparedSubmission, error) {
	return &PreparedSubmission{Op: "tools/list", Kind: KindQuery}, nil
}

func (b *blockingStubPreflight) ListLookups(context.Context, PreflightContext) ([]LookupSpec, error) {
	return []LookupSpec{}, nil
}

func (b *blockingStubPreflight) RunLookup(context.Context, string, map[string]any, PreflightContext) (LookupResult, error) {
	return LookupDocument{}, nil
}
