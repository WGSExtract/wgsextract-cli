package jobs

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func BenchmarkJobDetailsPage(b *testing.B) {
	history := &HistoryStore{entries: make(map[string]*historyEntry)}
	for i := range 5_000 {
		id := fmt.Sprintf("job-%05d", i)
		history.entries[id] = &historyEntry{
			status: StatusSucceeded,
			detailFull: JobDetail{
				ID:         id,
				Status:     StatusSucceeded,
				Created:    "2026-01-01T00:00:00Z",
				createdSeq: uint64(i + 1),
				Inputs:     &JobInputs{Paths: []string{"/inputs/sample.bam"}},
				Origin:     &JobOrigin{Surface: "library", People: []string{"person-1"}},
			},
		}
	}
	mgr := &Manager{history: history}
	b.Run("full", func(b *testing.B) {
		b.ReportAllocs()
		for b.Loop() {
			_ = mgr.Details("", true)
		}
	})
	b.Run("page-50", func(b *testing.B) {
		b.ReportAllocs()
		for b.Loop() {
			_, _ = mgr.DetailsPage("", true, 100, 50)
		}
	})
}

func TestJobDetailsPage(t *testing.T) {
	first := JobDetail{
		ID: "first", Status: StatusSucceeded, Created: "2026-01-01T00:00:00Z",
		Inputs: &JobInputs{Paths: []string{"/inputs/sample.bam"}},
	}
	last := JobDetail{ID: "last", Status: StatusSucceeded, Created: "2026-01-01T00:00:02Z"}
	manager := &Manager{
		history: &HistoryStore{entries: map[string]*historyEntry{
			"first": {status: first.Status, detailFull: first, detailRemote: JobDetail{
				ID: first.ID, Status: first.Status, Created: first.Created,
			}},
			"last": {status: last.Status, detailFull: last, detailRemote: last},
		}},
		jobs: map[string]*managedJob{
			"first":  {rec: &JobRecord{ID: first.ID, Status: StatusRunning, Created: first.Created}},
			"middle": {rec: &JobRecord{ID: "middle", Status: StatusRunning, Created: "2026-01-01T00:00:01Z"}},
		},
	}
	page, more := manager.DetailsPage("", true, 0, 2)
	if !more || len(page) != 2 || page[0].ID != "first" || page[0].Status != StatusSucceeded || page[1].ID != "middle" {
		t.Fatalf("first page = %+v, more = %v", page, more)
	}
	page[0].Inputs.Paths[0] = "/mutated"
	page, more = manager.DetailsPage("succeeded", true, 0, 1)
	if !more || len(page) != 1 || page[0].Inputs.Paths[0] != "/inputs/sample.bam" {
		t.Fatalf("filtered page = %+v, more = %v", page, more)
	}
	remote, more := manager.RemoteDetailsPage("", 0, 1)
	if !more || len(remote) != 1 || remote[0].ID != "first" || remote[0].Inputs != nil {
		t.Fatalf("remote page = %+v, more = %v", remote, more)
	}
	page, more = manager.DetailsPage("", true, 2, 0)
	if more || len(page) != 1 || page[0].ID != "last" {
		t.Fatalf("last page = %+v, more = %v", page, more)
	}
}

func newClockedResultSpawner(build func(spec WorkerLaunchSpec) map[string]any) WorkerSpawner {
	return &fakeSpawner{
		handler: func(spec WorkerLaunchSpec) *fakeWorker {
			return newFakeWorker(spec, func(_ context.Context, _ WorkerRequest, _ io.Reader, stdout io.Writer, _ io.Writer, _ <-chan struct{}) (int, string) {
				var res map[string]any
				if build != nil {
					res = build(spec)
				}
				if res == nil {
					res = map[string]any{"status": "ok", "exit_code": 0}
				}
				enc, _ := json.Marshal(map[string]any{
					"event":  "result",
					"result": res,
				})
				fmt.Fprintln(stdout, string(enc))
				return 0, ""
			})
		},
	}
}

func assertNoInternalOrderFieldsInJSON(t *testing.T, label string, payload any) {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("marshal %s: %v", label, err)
	}
	s := string(raw)
	for _, forbidden := range []string{"created_seq", "finished_seq", "created_ns", "started_ns", "finished_ns"} {
		if strings.Contains(s, forbidden) {
			t.Fatalf("wire projection %s leaked internal field %q: %s", label, forbidden, s)
		}
	}
}

func TestSameSecondAndBackwardClockJobListingOrder(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()

	var clockMu sync.Mutex
	curTime := time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC)
	setClock := func(ts time.Time) {
		clockMu.Lock()
		curTime = ts
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	spawner := newClockedResultSpawner(nil)
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	// Older job has lexicographically LARGER UUID; newer job has SMALLER UUID within the exact same wall-clock second.
	idFirst := "ffffffff-0000-4000-8000-000000000001"
	idSecond := "00000000-0000-4000-8000-000000000002"

	s1, err := mgr.Submit(SubmitRequest{ID: idFirst, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit first: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s1.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait first: %v", err)
	}

	setClock(time.Date(2026, 12, 16, 12, 0, 0, 250_000_000, time.UTC))
	s2, err := mgr.Submit(SubmitRequest{ID: idSecond, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit second: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s2.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait second: %v", err)
	}

	checkOrder := func(label string, m *Manager, wantIDs []string) {
		t.Helper()
		sums := m.Summaries("")
		assertNoInternalOrderFieldsInJSON(t, label+"/Summaries", sums)
		if len(sums) != len(wantIDs) {
			t.Fatalf("%s Summaries len=%d, want %d", label, len(sums), len(wantIDs))
		}
		for i, want := range wantIDs {
			if sums[i].ID != want {
				t.Fatalf("%s Summaries[%d].ID = %s, want %s (full=%v)", label, i, sums[i].ID, want, sums)
			}
		}

		dets := m.Details("", true)
		assertNoInternalOrderFieldsInJSON(t, label+"/Details", dets)
		for i, want := range wantIDs {
			if dets[i].ID != want {
				t.Fatalf("%s Details[%d].ID = %s, want %s", label, i, dets[i].ID, want)
			}
		}

		rdets := m.RemoteDetails("")
		assertNoInternalOrderFieldsInJSON(t, label+"/RemoteDetails", rdets)
		for i, want := range wantIDs {
			if rdets[i].ID != want {
				t.Fatalf("%s RemoteDetails[%d].ID = %s, want %s", label, i, rdets[i].ID, want)
			}
		}

		hSums := m.History().Summaries("")
		for i, want := range wantIDs {
			if hSums[i].ID != want {
				t.Fatalf("%s History.Summaries[%d].ID = %s, want %s", label, i, hSums[i].ID, want)
			}
		}
		hDets := m.History().Details("", true)
		for i, want := range wantIDs {
			if hDets[i].ID != want {
				t.Fatalf("%s History.Details[%d].ID = %s, want %s", label, i, hDets[i].ID, want)
			}
		}
		hRDets := m.History().RemoteDetails("")
		for i, want := range wantIDs {
			if hRDets[i].ID != want {
				t.Fatalf("%s History.RemoteDetails[%d].ID = %s, want %s", label, i, hRDets[i].ID, want)
			}
		}
	}

	checkOrder("same-second", mgr, []string{idFirst, idSecond})

	// Restart daemon on the same StateDir AND step wall clock BACKWARDS by 1 hour.
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close before restart: %v", err)
	}
	setClock(time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC))

	reopened, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager after restart: %v", err)
	}
	defer func() { _ = reopened.Close(context.Background()) }()

	idThird := "00000000-0000-4000-8000-000000000001"
	s3, err := reopened.Submit(SubmitRequest{ID: idThird, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit third after restart: %v", err)
	}
	if _, err := reopened.Wait(context.Background(), s3.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait third after restart: %v", err)
	}

	checkOrder("post-restart-backward-clock", reopened, []string{idFirst, idSecond, idThird})
}

func TestSameSecondAndBackwardClockHistoryPruneRetainsNewest(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()

	var clockMu sync.Mutex
	curTime := time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC)
	setClock := func(ts time.Time) {
		clockMu.Lock()
		curTime = ts
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	spawner := newClockedResultSpawner(nil)
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
		HistoryPolicy: HistoryPolicy{
			MinJobs:  10,
			MaxBytes: DefaultHistoryMaxBytes,
			Explicit: true,
		},
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	idFirst := "ffffffff-0000-4000-8000-000000000001"
	idSecond := "00000000-0000-4000-8000-000000000002"

	s1, err := mgr.Submit(SubmitRequest{ID: idFirst, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit first: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s1.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait first: %v", err)
	}

	setClock(time.Date(2026, 12, 16, 12, 0, 0, 300_000_000, time.UTC))
	s2, err := mgr.Submit(SubmitRequest{ID: idSecond, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit second: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s2.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait second: %v", err)
	}

	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	// Equalize on-disk record mtimes (simulating coarse-mtime filesystem / same-tick writes).
	jobsDir := filepath.Join(stateDir, "jobs")
	sameMtime := time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)
	for _, id := range []string{idFirst, idSecond} {
		if err := os.Chtimes(filepath.Join(jobsDir, id+".json"), sameMtime, sameMtime); err != nil {
			t.Fatalf("Chtimes %s: %v", id, err)
		}
	}

	// Reopen with MinJobs=1, MaxBytes=1 so startup Prune reclaims the older record and retains the newer one.
	prunedMgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
		HistoryPolicy: HistoryPolicy{
			MinJobs:  1,
			MaxBytes: 1,
			Explicit: true,
		},
	}))
	if err != nil {
		t.Fatalf("NewManager prune pass 1: %v", err)
	}
	remaining := prunedMgr.History().FinishedIDs()
	if len(remaining) != 1 || remaining[0] != idSecond {
		_ = prunedMgr.Close(context.Background())
		t.Fatalf("same-second prune retained %v, want [%s] (newer job with smaller UUID)", remaining, idSecond)
	}

	// Step clock BACKWARDS by 1 hour and submit a third job with an even smaller UUID.
	// Prune must now reclaim idSecond and retain idThird!
	setClock(time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC))
	idThird := "00000000-0000-4000-8000-000000000001"
	s3, err := prunedMgr.Submit(SubmitRequest{ID: idThird, Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		_ = prunedMgr.Close(context.Background())
		t.Fatalf("Submit third: %v", err)
	}
	if _, err := prunedMgr.Wait(context.Background(), s3.ID(), 5*time.Second); err != nil {
		_ = prunedMgr.Close(context.Background())
		t.Fatalf("Wait third: %v", err)
	}
	if err := prunedMgr.Close(context.Background()); err != nil {
		t.Fatalf("Close pruneMgr: %v", err)
	}

	// Re-verify remaining after durable prune.
	verifyStore, err := NewHistoryStore(jobsDir, HistoryPolicy{MinJobs: 1, MaxBytes: 1, Explicit: true}, nowFn)
	if err != nil {
		t.Fatalf("NewHistoryStore: %v", err)
	}
	defer func() { _ = verifyStore.Close() }()
	verifyStore.Prune(nil)
	remaining2 := verifyStore.FinishedIDs()
	if len(remaining2) != 1 || remaining2[0] != idThird {
		t.Fatalf("backward-clock prune retained %v, want [%s]", remaining2, idThird)
	}
}

func TestSameSecondAndBackwardClockCoverageEnrichmentSelectsLatest(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	inputPath := filepath.Join(t.TempDir(), "sample.cram")
	const targetSize int64 = 123456789
	const targetMtime = "2026-12-16T11:00:00+00:00"
	const targetFP = "wgse-fp1:0000000000000000000000000000000000000000000000000000000000000abc"

	var clockMu sync.Mutex
	curTime := time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC)
	setClock := func(ts time.Time) {
		clockMu.Lock()
		curTime = ts
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	spawner := newClockedResultSpawner(func(spec WorkerLaunchSpec) map[string]any {
		depth, _ := spec.Request.Params["_depth"].(float64)
		return map[string]any{
			"status":    "ok",
			"exit_code": 0,
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "cram",
				"path":        inputPath,
				"exists":      true,
				"size_bytes":  targetSize,
				"mtime":       targetMtime,
				"fingerprint": targetFP,
			}},
			"metrics": map[string]any{
				"ard_mapped":       depth,
				"reads_mapped_pct": 99.2,
			},
			"details": map[string]any{
				"refined_ns":   true,
				"depth_method": "mapped reads x mean read length / effective genome length",
				"chromosomes": []any{
					map[string]any{"Seq Name": "chr1", "Map ARD": fmt.Sprintf("%.1f", depth), "# Segs Map": 1000},
				},
			},
		}
	})

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	idFirst := "ffffffff-0000-4000-8000-000000000001"
	idSecond := "00000000-0000-4000-8000-000000000002"

	s1, err := mgr.Submit(SubmitRequest{
		ID:     idFirst,
		Op:     CoverageOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_depth": 15.0},
	})
	if err != nil {
		t.Fatalf("Submit first coverage: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s1.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait first coverage: %v", err)
	}

	setClock(time.Date(2026, 12, 16, 12, 0, 0, 400_000_000, time.UTC))
	s2, err := mgr.Submit(SubmitRequest{
		ID:     idSecond,
		Op:     CoverageOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_depth": 31.5},
	})
	if err != nil {
		t.Fatalf("Submit second coverage: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s2.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait second coverage: %v", err)
	}
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	// Equalize record file mtimes so coarse-mtime filesystems cannot mask whole-second collisions.
	jobsDir := filepath.Join(stateDir, "jobs")
	sameMtime := time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)
	for _, id := range []string{idFirst, idSecond} {
		if err := os.Chtimes(filepath.Join(jobsDir, id+".json"), sameMtime, sameMtime); err != nil {
			t.Fatalf("Chtimes %s: %v", id, err)
		}
	}

	reopened, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager reopen: %v", err)
	}
	defer func() { _ = reopened.Close(context.Background()) }()

	query := []CoverageQueryTarget{{
		Key:       "file-1",
		Path:      inputPath,
		SizeBytes: targetSize,
	}}
	cands := reopened.MatchWholeFileCoverageCandidates(query, nil, 8)
	if len(cands["file-1"]) != 1 || cands["file-1"][0].JobID != idSecond {
		t.Fatalf("same-second coverage winner = %+v, want JobID=%s", cands["file-1"], idSecond)
	}

	// Step wall clock BACKWARDS by 1 hour after restart and run a third coverage job with smallest UUID.
	setClock(time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC))
	idThird := "00000000-0000-4000-8000-000000000001"
	s3, err := reopened.Submit(SubmitRequest{
		ID:     idThird,
		Op:     CoverageOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_depth": 45.0},
	})
	if err != nil {
		t.Fatalf("Submit third coverage: %v", err)
	}
	if _, err := reopened.Wait(context.Background(), s3.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait third coverage: %v", err)
	}

	cands2 := reopened.MatchWholeFileCoverageCandidates(query, nil, 8)
	if len(cands2["file-1"]) != 1 || cands2["file-1"][0].JobID != idThird {
		t.Fatalf("backward-clock coverage winner = %+v, want JobID=%s", cands2["file-1"], idThird)
	}
}

func TestSameSecondAndBackwardClockSexEnrichmentSelectsLatest(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	inputPath := filepath.Join(t.TempDir(), "sample.txt")
	const targetSize int64 = 512
	const targetMtime = "2026-12-16T11:00:00+00:00"
	const targetFP = "wgse-fp1:0000000000000000000000000000000000000000000000000000000000000def"
	mtimeNs := time.Date(2026, 12, 16, 11, 0, 0, 0, time.UTC).UnixNano()

	var clockMu sync.Mutex
	curTime := time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC)
	setClock := func(ts time.Time) {
		clockMu.Lock()
		curTime = ts
		clockMu.Unlock()
	}
	nowFn := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return curTime
	}

	spawner := newClockedResultSpawner(func(spec WorkerLaunchSpec) map[string]any {
		sexVal, _ := spec.Request.Params["_sex"].(string)
		return map[string]any{
			"status":    "ok",
			"exit_code": 0,
			"inputs": []any{map[string]any{
				"role":        "input",
				"kind":        "txt",
				"path":        inputPath,
				"exists":      true,
				"size_bytes":  targetSize,
				"mtime":       targetMtime,
				"fingerprint": targetFP,
			}},
			"metrics": map[string]any{
				"sex":            sexVal,
				"sex_method":     "microarray sex-chromosome markers",
				"sex_confidence": "high",
				"declared":       false,
			},
			"details": map[string]any{
				"sex_inference_version": 8,
				"input_signature": map[string]any{
					"size":        targetSize,
					"mtime_ns":    mtimeNs,
					"ctime_ns":    mtimeNs,
					"device":      7,
					"inode":       99,
					"fingerprint": targetFP,
				},
				"observed": map[string]any{
					"value":      sexVal,
					"method":     "microarray sex-chromosome markers",
					"confidence": "high",
				},
			},
		}
	})

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	idFirst := "ffffffff-0000-4000-8000-000000000001"
	idSecond := "00000000-0000-4000-8000-000000000002"

	s1, err := mgr.Submit(SubmitRequest{
		ID:     idFirst,
		Op:     DetectSexOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_sex": "Female"},
	})
	if err != nil {
		t.Fatalf("Submit first sex: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s1.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait first sex: %v", err)
	}

	setClock(time.Date(2026, 12, 16, 12, 0, 0, 450_000_000, time.UTC))
	s2, err := mgr.Submit(SubmitRequest{
		ID:     idSecond,
		Op:     DetectSexOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_sex": "Male"},
	})
	if err != nil {
		t.Fatalf("Submit second sex: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s2.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait second sex: %v", err)
	}
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	jobsDir := filepath.Join(stateDir, "jobs")
	sameMtime := time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)
	for _, id := range []string{idFirst, idSecond} {
		if err := os.Chtimes(filepath.Join(jobsDir, id+".json"), sameMtime, sameMtime); err != nil {
			t.Fatalf("Chtimes %s: %v", id, err)
		}
	}

	reopened, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      nowFn,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager reopen: %v", err)
	}
	defer func() { _ = reopened.Close(context.Background()) }()

	targets := []CoverageQueryTarget{{
		Key:              "file-1",
		Path:             inputPath,
		SizeBytes:        targetSize,
		MtimeNs:          mtimeNs,
		CtimeNs:          mtimeNs,
		Device:           7,
		Inode:            "99",
		HasStampIdentity: true,
	}}
	cands := reopened.MatchSexCandidates(targets, nil, 8)
	if len(cands["file-1"]) != 1 || cands["file-1"][0].JobID != idSecond {
		t.Fatalf("same-second sex winner = %+v, want JobID=%s", cands["file-1"], idSecond)
	}

	// Step wall clock BACKWARDS by 1 hour after restart and run a third sex job with smallest UUID.
	setClock(time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC))
	idThird := "00000000-0000-4000-8000-000000000001"
	s3, err := reopened.Submit(SubmitRequest{
		ID:     idThird,
		Op:     DetectSexOp,
		Kind:   KindJob,
		Params: map[string]any{"input": inputPath, "_sex": "Female"},
	})
	if err != nil {
		t.Fatalf("Submit third sex: %v", err)
	}
	if _, err := reopened.Wait(context.Background(), s3.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait third sex: %v", err)
	}

	cands2 := reopened.MatchSexCandidates(targets, nil, 8)
	if len(cands2["file-1"]) != 1 || cands2["file-1"][0].JobID != idThird {
		t.Fatalf("backward-clock sex winner = %+v, want JobID=%s", cands2["file-1"], idThird)
	}
}

func TestConcurrentSubmitMonotonicOrderUnderRace(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	fixedNow := func() time.Time {
		return time.Date(2026, 12, 16, 12, 0, 0, 500_000_000, time.UTC)
	}

	spawner := newClockedResultSpawner(nil)
	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		MaxJobs:  4,
		Now:      fixedNow,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	const n = 12
	var wg sync.WaitGroup
	errs := make(chan error, n)
	ids := make(chan string, n)
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			id := fmt.Sprintf("%08x-0000-4000-8000-%012d", n-idx, idx)
			snap, serr := mgr.Submit(SubmitRequest{ID: id, Op: "qc/coverage", Kind: KindJob})
			if serr != nil {
				errs <- serr
				return
			}
			if _, werr := mgr.Wait(context.Background(), snap.ID(), 5*time.Second); werr != nil {
				errs <- werr
				return
			}
			ids <- snap.ID()
		}(i)
	}
	wg.Wait()
	close(errs)
	close(ids)
	for e := range errs {
		t.Fatalf("concurrent submit/wait error: %v", e)
	}

	beforeRestart := mgr.Summaries("")
	if len(beforeRestart) != n {
		t.Fatalf("expected %d summaries before restart, got %d", n, len(beforeRestart))
	}
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close: %v", err)
	}

	reopened, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      fixedNow,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager reopen: %v", err)
	}
	defer func() { _ = reopened.Close(context.Background()) }()

	afterRestart := reopened.Summaries("")
	if len(afterRestart) != n {
		t.Fatalf("expected %d summaries after restart, got %d", n, len(afterRestart))
	}
	seenSeqs := make(map[uint64]string, 2*n)
	var prevCreatedSeq uint64
	for i := 0; i < n; i++ {
		if afterRestart[i].ID != beforeRestart[i].ID {
			t.Fatalf("listing order drifted across restart at index %d: got %s, want %s",
				i, afterRestart[i].ID, beforeRestart[i].ID)
		}
		rec, rerr := reopened.History().Get(afterRestart[i].ID)
		if rerr != nil || rec == nil {
			t.Fatalf("History.Get(%s): rec=%v err=%v", afterRestart[i].ID, rec, rerr)
		}
		if rec.CreatedSeq == 0 || rec.FinishedSeq == 0 {
			t.Fatalf("job %s missing persisted sequences: created_seq=%d finished_seq=%d",
				rec.ID, rec.CreatedSeq, rec.FinishedSeq)
		}
		if rec.CreatedSeq >= rec.FinishedSeq {
			t.Fatalf("job %s expected CreatedSeq < FinishedSeq, got %d >= %d",
				rec.ID, rec.CreatedSeq, rec.FinishedSeq)
		}
		if other, dup := seenSeqs[rec.CreatedSeq]; dup {
			t.Fatalf("duplicate CreatedSeq %d shared by %s and %s", rec.CreatedSeq, other, rec.ID)
		}
		seenSeqs[rec.CreatedSeq] = rec.ID + ":created"
		if other, dup := seenSeqs[rec.FinishedSeq]; dup {
			t.Fatalf("duplicate FinishedSeq %d shared by %s and %s", rec.FinishedSeq, other, rec.ID)
		}
		seenSeqs[rec.FinishedSeq] = rec.ID + ":finished"
		if rec.CreatedSeq <= prevCreatedSeq {
			t.Fatalf("listing CreatedSeq not strictly increasing at index %d: got %d <= prev %d",
				i, rec.CreatedSeq, prevCreatedSeq)
		}
		prevCreatedSeq = rec.CreatedSeq
	}
}

func TestSubmitBatchPreservesSubmissionOrderWithinSameSecond(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	fixedNow := func() time.Time {
		return time.Date(2026, 12, 16, 12, 0, 0, 250_000_000, time.UTC)
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      fixedNow,
		Spawner:  newClockedResultSpawner(nil),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	wantIDs := []string{
		"ffffffff-0000-4000-8000-000000000003",
		"88888888-0000-4000-8000-000000000002",
		"00000000-0000-4000-8000-000000000001",
	}
	reqs := make([]SubmitRequest, len(wantIDs))
	for i, id := range wantIDs {
		reqs[i] = SubmitRequest{ID: id, Op: "qc/coverage", Kind: KindJob}
	}
	if _, err := mgr.SubmitBatch(reqs); err != nil {
		t.Fatalf("SubmitBatch: %v", err)
	}
	for _, id := range wantIDs {
		if _, err := mgr.Wait(context.Background(), id, 5*time.Second); err != nil {
			t.Fatalf("Wait %s: %v", id, err)
		}
	}

	sums := mgr.Summaries("")
	if len(sums) != len(wantIDs) {
		t.Fatalf("Summaries len=%d, want %d", len(sums), len(wantIDs))
	}
	for i, want := range wantIDs {
		if sums[i].ID != want {
			t.Fatalf("batch Summaries[%d].ID = %s, want %s", i, sums[i].ID, want)
		}
	}
}
