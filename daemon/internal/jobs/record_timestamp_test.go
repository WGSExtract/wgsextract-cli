package jobs

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestJobRecordExactNsPersistenceAndWireExclusion(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()

	created := time.Date(2026, 12, 16, 4, 5, 54, 100_000_000, time.UTC)
	start := time.Date(2026, 12, 16, 4, 5, 54, 250_000_000, time.UTC)
	finish := time.Date(2026, 12, 16, 4, 5, 54, 600_000_000, time.UTC)
	createdStr := JobTimestamp(created)
	startStr := JobTimestamp(start)
	finishStr := JobTimestamp(finish)

	rec := &JobRecord{
		Schema:      RecordSchema,
		ID:          "job-exact-ns",
		Op:          "lineage/y",
		Kind:        KindJob,
		Params:      map[string]any{"input": "/tmp/a.vcf.gz"},
		Status:      StatusSucceeded,
		Created:     createdStr,
		CreatedNs:   created.UnixNano(),
		CreatedSeq:  7,
		Started:     &startStr,
		StartedNs:   start.UnixNano(),
		Finished:    &finishStr,
		FinishedNs:  finish.UnixNano(),
		FinishedSeq: 8,
	}

	if err := SaveRecord(dir, rec); err != nil {
		t.Fatalf("SaveRecord: %v", err)
	}
	diskRaw, err := os.ReadFile(filepath.Join(dir, rec.ID+".json"))
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	for _, key := range []string{`"created_ns"`, `"created_seq"`, `"started_ns"`, `"finished_ns"`, `"finished_seq"`} {
		if !strings.Contains(string(diskRaw), key) {
			t.Fatalf("expected on-disk job record to persist %s, got: %s", key, string(diskRaw))
		}
	}

	loaded, err := ReadRecord(filepath.Join(dir, rec.ID+".json"))
	if err != nil {
		t.Fatalf("ReadRecord: %v", err)
	}
	if loaded.CreatedNs != created.UnixNano() || loaded.CreatedSeq != 7 ||
		loaded.StartedNs != start.UnixNano() ||
		loaded.FinishedNs != finish.UnixNano() || loaded.FinishedSeq != 8 {
		t.Fatalf("round-trip ns/seq mismatch: got created=(%d,%d) started=%d finished=(%d,%d)",
			loaded.CreatedNs, loaded.CreatedSeq, loaded.StartedNs, loaded.FinishedNs, loaded.FinishedSeq)
	}

	snap := NewJobSnapshot(loaded, nil)
	if snap.CreatedNs() != created.UnixNano() || snap.CreatedSeq() != 7 ||
		snap.StartedNs() != start.UnixNano() ||
		snap.FinishedNs() != finish.UnixNano() || snap.FinishedSeq() != 8 {
		t.Fatalf("snapshot ns/seq mismatch: got created=(%d,%d) started=%d finished=(%d,%d)",
			snap.CreatedNs(), snap.CreatedSeq(), snap.StartedNs(), snap.FinishedNs(), snap.FinishedSeq())
	}

	// Public HTTP projections must never serialize internal *_ns or *_seq fields.
	for name, val := range map[string]any{
		"summary":       loaded.Summary(),
		"detail":        loaded.Detail(nil, true),
		"remote_detail": loaded.RemoteDetail(nil),
		"view_full":     snap.View(ViewOptions{Full: true, IncludeInputs: true}),
		"view_compact":  snap.View(ViewOptions{Full: false, IncludeInputs: true}),
		"view_remote":   snap.View(ViewOptions{RedactRemote: true}),
	} {
		raw, merr := json.Marshal(val)
		if merr != nil {
			t.Fatalf("marshal %s: %v", name, merr)
		}
		for _, forbidden := range []string{"created_ns", "created_seq", "started_ns", "finished_ns", "finished_seq"} {
			if strings.Contains(string(raw), forbidden) {
				t.Fatalf("wire projection %s leaked internal field %q: %s", name, forbidden, string(raw))
			}
		}
	}

	// Legacy record without *_ns or *_seq omits them when zero and loads with 0.
	legacy := &JobRecord{
		Schema:   RecordSchema,
		ID:       "job-legacy-sec",
		Op:       "lineage/y",
		Kind:     KindJob,
		Params:   map[string]any{},
		Status:   StatusSucceeded,
		Created:  startStr,
		Started:  &startStr,
		Finished: &finishStr,
	}
	if err := SaveRecord(dir, legacy); err != nil {
		t.Fatalf("SaveRecord legacy: %v", err)
	}
	legacyRaw, err := os.ReadFile(filepath.Join(dir, legacy.ID+".json"))
	if err != nil {
		t.Fatalf("ReadFile legacy: %v", err)
	}
	for _, omitted := range []string{"created_ns", "created_seq", "started_ns", "finished_ns", "finished_seq"} {
		if strings.Contains(string(legacyRaw), omitted) {
			t.Fatalf("expected zero %s to be omitted, got: %s", omitted, string(legacyRaw))
		}
	}
}

func TestLegacyFallbackAndMixedOrderStrictTransitivity(t *testing.T) {
	t.Parallel()

	// Legacy records without seq fall back to ns, then RFC3339, then ID.
	legOld := (&JobRecord{
		ID:       "ffffffff-0000-4000-8000-000000000001",
		Op:       "lineage/y",
		Status:   StatusSucceeded,
		Created:  "2026-12-16T04:05:54+00:00",
		Finished: ptrStr("2026-12-16T04:05:54+00:00"),
	}).Summary()
	legNsNewer := (&JobRecord{
		ID:         "00000000-0000-4000-8000-000000000002",
		Op:         "lineage/y",
		Status:     StatusSucceeded,
		Created:    "2026-12-16T04:05:54+00:00",
		CreatedNs:  time.Date(2026, 12, 16, 4, 5, 54, 500_000_000, time.UTC).UnixNano(),
		Finished:   ptrStr("2026-12-16T04:05:54+00:00"),
		FinishedNs: time.Date(2026, 12, 16, 4, 5, 54, 600_000_000, time.UTC).UnixNano(),
	}).Summary()

	if !compareSummaryCreatedAsc(legOld, legNsNewer) || compareSummaryCreatedAsc(legNsNewer, legOld) {
		t.Fatalf("expected legacy ns record to sort after legacy whole-second record")
	}
	if !CompareSummaryFinishedDesc(legNsNewer, legOld) || CompareSummaryFinishedDesc(legOld, legNsNewer) {
		t.Fatalf("expected legacy FinishedNs record to win CompareSummaryFinishedDesc")
	}

	// Legacy records tied on Finished must fall straight through to descending ID
	// (matching documented finished DESC, job_id DESC tie-breaking), ignoring Created.
	legEarlierCreatedLargerID := (&JobRecord{
		ID:       "ffffffff-0000-4000-8000-000000000001",
		Op:       "lineage/y",
		Status:   StatusSucceeded,
		Created:  "2026-12-16T04:00:00+00:00",
		Finished: ptrStr("2026-12-16T04:05:54+00:00"),
	}).Summary()
	legLaterCreatedSmallerID := (&JobRecord{
		ID:       "00000000-0000-4000-8000-000000000002",
		Op:       "lineage/y",
		Status:   StatusSucceeded,
		Created:  "2026-12-16T04:05:00+00:00",
		Finished: ptrStr("2026-12-16T04:05:54+00:00"),
	}).Summary()
	if !CompareSummaryFinishedDesc(legEarlierCreatedLargerID, legLaterCreatedSmallerID) ||
		CompareSummaryFinishedDesc(legLaterCreatedSmallerID, legEarlierCreatedLargerID) {
		t.Fatalf("expected legacy finish-tie to break by descending job ID rather than Created")
	}

	// Verify strict transitivity across mixed legacy + backward-clock sequenced records:
	// legMid (seq=0, T=12:00:00), seq1 (seq=1, T=13:00:00), seq2 (seq=2, T=11:00:00).
	keys := []orderKey{
		{seq: 0, ts: "2026-12-16T12:00:00+00:00"},
		{seq: 1, ns: time.Date(2026, 12, 16, 13, 0, 0, 0, time.UTC).UnixNano(), ts: "2026-12-16T13:00:00+00:00"},
		{seq: 2, ns: time.Date(2026, 12, 16, 11, 0, 0, 0, time.UTC).UnixNano(), ts: "2026-12-16T11:00:00+00:00"},
	}
	for i := range keys {
		if compareOrderKey(keys[i], keys[i]) != 0 {
			t.Fatalf("irreflexivity violated for keys[%d]", i)
		}
		for j := range keys {
			cIJ := compareOrderKey(keys[i], keys[j])
			cJI := compareOrderKey(keys[j], keys[i])
			if cIJ != -cJI {
				t.Fatalf("antisymmetry violated for (%d,%d): %d vs %d", i, j, cIJ, cJI)
			}
			for k := range keys {
				cJK := compareOrderKey(keys[j], keys[k])
				cIK := compareOrderKey(keys[i], keys[k])
				if cIJ < 0 && cJK < 0 && cIK >= 0 {
					t.Fatalf("transitivity violated for (%d,%d,%d)", i, j, k)
				}
			}
		}
	}
}

func TestOrphanRecoveryPreservesMonotonicSequenceAcrossRestart(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	jobsDir := filepath.Join(stateDir, "jobs")
	if err := os.MkdirAll(jobsDir, 0o700); err != nil {
		t.Fatal(err)
	}

	// Orphan sorts alphabetically BEFORE finished record, yet finished record has higher seq (5).
	orphanID := "00000000-0000-4000-8000-000000000001"
	doneID := "ffffffff-0000-4000-8000-000000000002"
	ts := "2026-12-16T12:00:00+00:00"
	if err := SaveRecord(jobsDir, &JobRecord{
		Schema:     RecordSchema,
		ID:         orphanID,
		Op:         "qc/coverage",
		Kind:       KindJob,
		Params:     map[string]any{},
		Status:     StatusRunning,
		Created:    ts,
		CreatedSeq: 2,
	}); err != nil {
		t.Fatal(err)
	}
	if err := SaveRecord(jobsDir, &JobRecord{
		Schema:      RecordSchema,
		ID:          doneID,
		Op:          "qc/coverage",
		Kind:        KindJob,
		Params:      map[string]any{},
		Status:      StatusSucceeded,
		Created:     ts,
		CreatedSeq:  1,
		Finished:    ptrStr(ts),
		FinishedSeq: 5,
	}); err != nil {
		t.Fatal(err)
	}

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      func() time.Time { return time.Date(2026, 12, 16, 11, 0, 0, 0, time.UTC) },
		Spawner:  newClockedResultSpawner(nil),
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	recovered, err := mgr.History().Get(orphanID)
	if err != nil || recovered == nil {
		t.Fatalf("Get orphan: rec=%v err=%v", recovered, err)
	}
	if recovered.FinishedSeq <= 5 {
		t.Fatalf("recovered orphan FinishedSeq = %d, want > 5", recovered.FinishedSeq)
	}
	if mgr.History().MaxSeq() != recovered.FinishedSeq {
		t.Fatalf("History.MaxSeq = %d, want %d", mgr.History().MaxSeq(), recovered.FinishedSeq)
	}

	newSnap, err := mgr.Submit(SubmitRequest{Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit after recovery: %v", err)
	}
	if newSnap.CreatedSeq() <= recovered.FinishedSeq {
		t.Fatalf("post-recovery CreatedSeq = %d, want > %d", newSnap.CreatedSeq(), recovered.FinishedSeq)
	}
}

func TestSequenceRestartAfterDeletingHistory(t *testing.T) {
	t.Parallel()
	stateDir := t.TempDir()
	fixedNow := func() time.Time {
		return time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)
	}
	spawner := newClockedResultSpawner(nil)

	mgr, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      fixedNow,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}

	s1, err := mgr.Submit(SubmitRequest{ID: "ffffffff-0000-4000-8000-000000000001", Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit 1: %v", err)
	}
	done1, err := mgr.Wait(context.Background(), s1.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait 1: %v", err)
	}
	s2, err := mgr.Submit(SubmitRequest{ID: "00000000-0000-4000-8000-000000000002", Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit 2: %v", err)
	}
	if _, err := mgr.Wait(context.Background(), s2.ID(), 5*time.Second); err != nil {
		t.Fatalf("Wait 2: %v", err)
	}

	// Partial deletion (remove newest job 2, keep job 1) + restart:
	// new job must get CreatedSeq > surviving job 1's FinishedSeq and order after job 1.
	if _, err := mgr.RemoveHistory([]string{s2.ID()}, false, true); err != nil {
		t.Fatalf("RemoveHistory partial: %v", err)
	}
	if err := mgr.Close(context.Background()); err != nil {
		t.Fatalf("Close 1: %v", err)
	}

	reopenedPartial, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      fixedNow,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager partial reopen: %v", err)
	}
	s3, err := reopenedPartial.Submit(SubmitRequest{ID: "00000000-0000-4000-8000-000000000003", Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		_ = reopenedPartial.Close(context.Background())
		t.Fatalf("Submit 3: %v", err)
	}
	if _, err := reopenedPartial.Wait(context.Background(), s3.ID(), 5*time.Second); err != nil {
		_ = reopenedPartial.Close(context.Background())
		t.Fatalf("Wait 3: %v", err)
	}
	if s3.CreatedSeq() <= done1.FinishedSeq() {
		_ = reopenedPartial.Close(context.Background())
		t.Fatalf("post-partial-delete CreatedSeq = %d, want > surviving FinishedSeq %d", s3.CreatedSeq(), done1.FinishedSeq())
	}
	sums := reopenedPartial.Summaries("")
	if len(sums) != 2 || sums[0].ID != s1.ID() || sums[1].ID != s3.ID() {
		_ = reopenedPartial.Close(context.Background())
		t.Fatalf("post-partial-delete Summaries = %v, want [%s %s]", sums, s1.ID(), s3.ID())
	}

	// Full history deletion + restart:
	// with no surviving records on disk, MaxSeq resets to 0 and new jobs start cleanly from 1.
	if _, err := reopenedPartial.RemoveHistory(nil, true, false); err != nil {
		_ = reopenedPartial.Close(context.Background())
		t.Fatalf("RemoveHistory all: %v", err)
	}
	if err := reopenedPartial.Close(context.Background()); err != nil {
		t.Fatalf("Close 2: %v", err)
	}

	reopenedEmpty, err := NewManager(testManagerOptions(t, ManagerOptions{
		StateDir: stateDir,
		Now:      fixedNow,
		Spawner:  spawner,
	}))
	if err != nil {
		t.Fatalf("NewManager empty reopen: %v", err)
	}
	defer func() { _ = reopenedEmpty.Close(context.Background()) }()

	if got := reopenedEmpty.History().MaxSeq(); got != 0 {
		t.Fatalf("empty reopened History.MaxSeq = %d, want 0", got)
	}
	s4, err := reopenedEmpty.Submit(SubmitRequest{ID: "ffffffff-0000-4000-8000-000000000004", Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit 4: %v", err)
	}
	done4, err := reopenedEmpty.Wait(context.Background(), s4.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait 4: %v", err)
	}
	s5, err := reopenedEmpty.Submit(SubmitRequest{ID: "00000000-0000-4000-8000-000000000005", Op: "qc/coverage", Kind: KindJob})
	if err != nil {
		t.Fatalf("Submit 5: %v", err)
	}
	done5, err := reopenedEmpty.Wait(context.Background(), s5.ID(), 5*time.Second)
	if err != nil {
		t.Fatalf("Wait 5: %v", err)
	}
	if done4.CreatedSeq() != 1 || done4.FinishedSeq() != 2 || done5.CreatedSeq() != 3 || done5.FinishedSeq() != 4 {
		t.Fatalf("post-empty-restart seqs = [(%d,%d), (%d,%d)], want [(1,2), (3,4)]",
			done4.CreatedSeq(), done4.FinishedSeq(), done5.CreatedSeq(), done5.FinishedSeq())
	}
	sumsEmpty := reopenedEmpty.Summaries("")
	if len(sumsEmpty) != 2 || sumsEmpty[0].ID != s4.ID() || sumsEmpty[1].ID != s5.ID() {
		t.Fatalf("post-empty-restart Summaries = %v, want [%s %s]", sumsEmpty, s4.ID(), s5.ID())
	}
}
