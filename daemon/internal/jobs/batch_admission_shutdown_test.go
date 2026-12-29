package jobs

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestSubmitBatchShutdownRollbackCompletesBeforeHistoryClose(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	id1 := "11111111-1111-4111-8111-111111111111"
	id2 := "22222222-2222-4222-8222-222222222222"

	closeDone := make(chan error, 1)
	var closeFinished atomic.Bool
	var rollbackObservedCloseStillWaiting atomic.Bool

	mgr.onBatchRecordSaved = func(index int, _ string) {
		if index != 0 {
			return
		}
		// Trigger Close() right after the first batch member record is persisted to disk.
		go func() {
			cerr := mgr.Close(context.Background())
			closeFinished.Store(true)
			closeDone <- cerr
		}()
		// Close broadcasts this condition when admission is stopped.
		mgr.mu.Lock()
		timedOut := false
		timer := time.AfterFunc(2*time.Second, func() { mgr.mu.Lock(); timedOut = true; mgr.cond.Broadcast(); mgr.mu.Unlock() })
		for !mgr.closing && !timedOut {
			mgr.cond.Wait()
		}
		closing := mgr.closing
		timer.Stop()
		mgr.mu.Unlock()
		if !closing {
			t.Fatal("shutdown did not reach closing transition")
		}
	}

	mgr.onBeforeBatchRollback = func() {
		// Give Close() an opportunity to race ahead if wg.Done() was mistakenly called early.
		time.Sleep(25 * time.Millisecond)
		if !closeFinished.Load() {
			rollbackObservedCloseStillWaiting.Store(true)
		}
	}

	_, submitErr := mgr.SubmitBatch([]SubmitRequest{
		{ID: id1, Op: "lineage/mt", Kind: KindJob, Params: map[string]any{"input": "/a.bam"}},
		{ID: id2, Op: "lineage/mt", Kind: KindJob, Params: map[string]any{"input": "/b.bam"}},
	})
	var reqErr *RequestError
	if !errors.As(submitErr, &reqErr) || reqErr.Status != 503 || reqErr.Code != "stopping" {
		t.Fatalf("expected 503 stopping on SubmitBatch during shutdown, got %v", submitErr)
	}

	select {
	case cerr := <-closeDone:
		if cerr != nil {
			t.Fatalf("Close returned error: %v", cerr)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for Close() to finish")
	}

	if !rollbackObservedCloseStillWaiting.Load() {
		t.Fatal("Close() returned before batch rollback completed; history root could have been closed during rollback")
	}

	// Verify zero persisted job JSON files remain on disk.
	entries, err := os.ReadDir(filepath.Join(stateDir, "jobs"))
	if err != nil {
		t.Fatalf("ReadDir(jobs): %v", err)
	}
	for _, de := range entries {
		if strings.HasSuffix(de.Name(), ".json") {
			t.Fatalf("found leftover unadmitted job record after rollback: %s", de.Name())
		}
	}

	// Reopen the exact same jobs directory and confirm restart recovery finds ZERO jobs (no interrupted zombies).
	reopened, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
	}))
	if err != nil {
		t.Fatalf("reopen NewManager: %v", err)
	}
	defer reopened.Close(context.Background())

	if recovered := reopened.RecoveredIDs(); len(recovered) != 0 {
		t.Fatalf("reopened manager expected 0 recovered interrupted jobs, got %v", recovered)
	}
	if listed := reopened.Summaries(""); len(listed) != 0 {
		t.Fatalf("reopened manager expected 0 jobs after rolled-back batch, got %d: %+v", len(listed), listed)
	}
}

func TestValidateBatchAdmissionPerMemberOnlineOnlyAndCoverageCheck(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	keyA := filepath.Join(root, "a.bam")
	keyB := filepath.Join(root, "b.bam")
	keyUncovered := filepath.Join(root, "c.bam")
	outA := filepath.Join(root, "out_a")
	outB := filepath.Join(root, "out_b")
	for _, d := range []string{outA, outB} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	id1 := "11111111-1111-4111-8111-111111111111"
	id2 := "22222222-2222-4222-8222-222222222222"
	id3 := "33333333-3333-4333-8333-333333333333"
	unionDigest := ComputeOnlineOnlyDigest([]string{keyA, keyB})

	batch := &PreparedAnalysisBatch{
		Members: []PreparedBatchMember{
			{
				ID: id1,
				PreparedSubmission: PreparedSubmission{
					Op:              "lineage/mt",
					Kind:            KindJob,
					Params:          map[string]any{"input": keyA, "outdir": outA},
					WriteFolders:    []string{outA},
					OnlineOnlyFiles: []string{"a.bam"},
					OnlineOnlyKeys:  []string{keyA},
				},
			},
			{
				ID: id2,
				PreparedSubmission: PreparedSubmission{
					Op:              "lineage/mt",
					Kind:            KindJob,
					Params:          map[string]any{"input": keyB, "outdir": outB},
					WriteFolders:    []string{outB},
					OnlineOnlyFiles: []string{"b.bam"},
					OnlineOnlyKeys:  []string{keyB},
				},
			},
			{
				ID: id3,
				PreparedSubmission: PreparedSubmission{
					Op:           "lineage/mt",
					Kind:         KindJob,
					Params:       map[string]any{"input": filepath.Join(root, "local.bam"), "outdir": outA},
					WriteFolders: []string{outA},
				},
			},
		},
		OnlineOnlyFiles:  []string{"a.bam", "b.bam"},
		OnlineOnlyKeys:   []string{keyA, keyB},
		OnlineOnlyDigest: unionDigest,
	}

	pctx := PreflightContext{Allowed: []string{root}}
	perMember, err := ValidateBatchAdmission(batch, pctx, true, unionDigest)
	if err != nil {
		t.Fatalf("ValidateBatchAdmission: %v", err)
	}
	if len(perMember) != 3 {
		t.Fatalf("expected 3 per-member approval slices, got %d", len(perMember))
	}
	if !reflect.DeepEqual(perMember[0], []string{keyA}) {
		t.Fatalf("member 0 got %v, want [%s] only", perMember[0], keyA)
	}
	if !reflect.DeepEqual(perMember[1], []string{keyB}) {
		t.Fatalf("member 1 got %v, want [%s] only", perMember[1], keyB)
	}
	if len(perMember[2]) != 0 {
		t.Fatalf("member 2 (local) expected empty approvals, got %v", perMember[2])
	}

	// Uncovered member key MUST be rejected with 409 even if the union digest itself matched.
	batch.Members[1].OnlineOnlyKeys = []string{keyUncovered}
	batch.Members[1].OnlineOnlyFiles = []string{"c.bam"}
	_, err = ValidateBatchAdmission(batch, pctx, true, unionDigest)
	var reqErr *RequestError
	if !errors.As(err, &reqErr) || reqErr.Status != 409 || reqErr.Code != "file_online_only" {
		t.Fatalf("expected 409 file_online_only for uncovered member key, got %v", err)
	}
}
