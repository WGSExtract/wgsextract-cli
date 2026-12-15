package jobs

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"path/filepath"
	"testing"
)

func decodeJobRecordFromJSON(t *testing.T, raw string) *JobRecord {
	t.Helper()
	var rec JobRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		t.Fatalf("unmarshal JobRecord: %v", err)
	}
	return &rec
}

func TestExtractCoverageReceiptParity(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

	// 1. Exact whole-file job with legacy rounded-zero Map ARD, ~% breadth, and metrics override.
	rec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
		"op": "info/calculate-coverage",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:05:00+00:00",
		"params": {"input": "/data/sample.cram"},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input",
				"kind": "cram",
				"path": "/data/sample.cram",
				"exists": true,
				"size_bytes": 4096,
				"mtime": "2026-04-11T12:00:00.123456+00:00",
				"fingerprint": "`+fp+`"
			}],
			"metrics": {"ard_mapped": 34.1, "reads_mapped_pct": 97.8, "avg_read_len": 150, "is_paired": true},
			"details": {
				"refined_ns": false,
				"depth_method": "mapped reads x mean read length / effective genome length",
				"metrics": {"ard_mapped": 10.0},
				"chromosomes": [
					{"Seq Name": "chr1", "Map ARD": "37.6", "# Segs Map": 1000, "Breadth Coverage": "~99.2%"},
					{"Seq Name": "chrY", "Map ARD": "0", "# Segs Map": 500, "Breadth Coverage": "12.5%"},
					{"Seq Name": "chrM", "Map ARD": "0", "# Segs Map": 0},
					{"Seq Name": "Total", "Map ARD": "34", "# Segs Map": 1500}
				]
			}
		}
	}`)

	receipt := ExtractCoverageReceipt(rec, 12345, false)
	if receipt == nil {
		t.Fatalf("expected valid coverage receipt, got nil")
	}
	if receipt.Summary.Scope != "whole_file" || receipt.Summary.Sampled {
		t.Fatalf("unexpected scope/sampled: %+v", receipt.Summary)
	}
	if receipt.Summary.MeanDepth == nil || math.Abs(*receipt.Summary.MeanDepth-34.1) > 1e-6 {
		t.Fatalf("expected result.metrics override mean_depth 34.1, got %v", receipt.Summary.MeanDepth)
	}
	if receipt.Summary.DepthMethod != "read_counts" || receipt.Summary.BreadthMethod != "exact" {
		t.Fatalf("unexpected methods: depth=%q breadth=%q", receipt.Summary.DepthMethod, receipt.Summary.BreadthMethod)
	}
	if receipt.Summary.NGapsExcluded == nil || *receipt.Summary.NGapsExcluded {
		t.Fatalf("expected n_gaps_excluded=false, got %v", receipt.Summary.NGapsExcluded)
	}
	if receipt.Summary.ReadLength == nil || *receipt.Summary.ReadLength != 150 || receipt.Summary.Paired == nil || !*receipt.Summary.Paired {
		t.Fatalf("expected read_length=150 paired=true, got %+v", receipt.Summary)
	}
	if len(receipt.Summary.Chromosomes) != 3 {
		t.Fatalf("expected 3 chromosomes (excluding Total), got %+v", receipt.Summary.Chromosomes)
	}
	// chrY had Map ARD == 0 with # Segs Map == 500 -> legacy rounded-zero depth dropped, breadth kept.
	if receipt.Summary.Chromosomes[1].Name != "chrY" || receipt.Summary.Chromosomes[1].Depth != nil ||
		receipt.Summary.Chromosomes[1].BreadthPct == nil || math.Abs(*receipt.Summary.Chromosomes[1].BreadthPct-12.5) > 1e-6 {
		t.Fatalf("unexpected chrY row: %+v", receipt.Summary.Chromosomes[1])
	}
	// chrM had Map ARD == 0 with # Segs Map == 0 -> exact 0 depth kept.
	if receipt.Summary.Chromosomes[2].Name != "chrM" || receipt.Summary.Chromosomes[2].Depth == nil || *receipt.Summary.Chromosomes[2].Depth != 0 {
		t.Fatalf("unexpected chrM row: %+v", receipt.Summary.Chromosomes[2])
	}

	// 2. Reject params.status=true query runs.
	statusRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "11111111-bbbb-4ccc-8ddd-eeeeeeeeeeee",
		"op": "info/calculate-coverage",
		"kind": "query",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"params": {"input": "/data/sample.cram", "status": true},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "cram", "path": "/data/sample.cram",
				"exists": true, "size_bytes": 4096,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {"ard_mapped": 34.1}
		}
	}`)
	if ExtractCoverageReceipt(statusRec, 0, false) != nil {
		t.Fatalf("expected nil receipt when params.status is true")
	}

	// 3. Reject conflicting params.region vs details.region.
	mismatchRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "22222222-bbbb-4ccc-8ddd-eeeeeeeeeeee",
		"op": "info/calculate-coverage",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"params": {"input": "/data/sample.cram", "region": "chr1"},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "cram", "path": "/data/sample.cram",
				"exists": true, "size_bytes": 4096,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"details": {"region": "chr2"}
		}
	}`)
	if ExtractCoverageReceipt(mismatchRec, 0, false) != nil {
		t.Fatalf("expected nil receipt on region mismatch")
	}
}

func TestCoverageIndexBoundsCandidatesAndIgnoresUnrelatedReceipts(t *testing.T) {
	t.Parallel()
	jobsDir := filepath.Join(t.TempDir(), "jobs")
	store, err := NewHistoryStore(jobsDir, HistoryPolicy{MinJobs: 500, MaxBytes: 64 << 20, Explicit: true}, nil)
	if err != nil {
		t.Fatalf("NewHistoryStore: %v", err)
	}
	defer func() { _ = store.Close() }()

	targetPath := filepath.Join(t.TempDir(), "visible.cram")
	const targetSize int64 = 8192
	const targetMtime = "2026-04-11T12:00:00+00:00"

	saveCov := func(id, path, finished, fpHex string, depth float64) {
		t.Helper()
		raw := fmt.Sprintf(`{
			"schema": "wgsextract.job/1",
			"id": %q,
			"op": "info/calculate-coverage",
			"kind": "job",
			"status": "succeeded",
			"created": %q,
			"finished": %q,
			"params": {"input": %q},
			"result": {
				"status": "ok",
				"inputs": [{
					"role": "input",
					"kind": "cram",
					"path": %q,
					"exists": true,
					"size_bytes": %d,
					"mtime": %q,
					"fingerprint": "wgse-fp1:%064s"
				}],
				"metrics": {"ard_mapped": %.1f, "reads_mapped_pct": 98.0},
				"details": {
					"refined_ns": true,
					"depth_method": "mapped reads x mean read length / effective genome length",
					"chromosomes": [{"Seq Name": "chr1", "Map ARD": "%.1f", "# Segs Map": 1000}]
				}
			}
		}`, id, finished, finished, path, path, targetSize, targetMtime, fpHex, depth, depth)
		if err := store.Save(decodeJobRecordFromJSON(t, raw)); err != nil {
			t.Fatalf("Save %s: %v", id, err)
		}
	}

	// 120 unrelated receipts for other files.
	unrelatedRoot := t.TempDir()
	for i := 0; i < 120; i++ {
		id := fmt.Sprintf("10000000-0000-4000-8000-%012d", i)
		p := filepath.Join(unrelatedRoot, fmt.Sprintf("other-%03d.cram", i))
		finished := fmt.Sprintf("2026-04-01T00:%02d:%02d+00:00", i/60, i%60)
		saveCov(id, p, finished, fmt.Sprintf("%x", i+1), 25.0)
	}

	// 25 jobs across 20 distinct digests for targetPath (plus 5 repeated runs for digest 19).
	for i := 0; i < 20; i++ {
		id := fmt.Sprintf("20000000-0000-4000-8000-%012d", i)
		finished := fmt.Sprintf("2026-04-10T00:%02d:00+00:00", i)
		saveCov(id, targetPath, finished, fmt.Sprintf("a%x", i), float64(10+i))
	}
	newestWinnerID := "20000000-0000-4000-8000-000000000099"
	saveCov(newestWinnerID, targetPath, "2026-04-10T01:00:00+00:00", "a13", 42.5) // supersedes i=19 (0x13)

	// Query ONLY targetPath with maxDigests=16.
	candsByKey := store.MatchWholeFileCoverageCandidates(
		[]CoverageQueryTarget{{
			Key:       "file-visible",
			Path:      targetPath,
			SizeBytes: targetSize,
		}},
		nil,
		16,
	)
	cands := candsByKey["file-visible"]
	if len(cands) != 16 {
		t.Fatalf("expected 16 bounded distinct digest candidates, got %d", len(cands))
	}

	// Verify the 4 oldest digests (i=0..3) were evicted and the newest digest (0x13) points to newestWinnerID.
	byFP := make(map[string]CoverageCandidate, len(cands))
	for _, c := range cands {
		byFP[c.Fingerprint] = c
	}
	for i := 0; i < 4; i++ {
		oldFP := fmt.Sprintf("wgse-fp1:%064s", fmt.Sprintf("a%x", i))
		if _, found := byFP[oldFP]; found {
			t.Fatalf("expected old digest i=%d to be evicted from top 16", i)
		}
	}
	winnerFP := fmt.Sprintf("wgse-fp1:%064s", "a13")
	if got := byFP[winnerFP]; got.JobID != newestWinnerID {
		t.Fatalf("expected winner digest %s to map to %s, got %+v", winnerFP, newestWinnerID, got)
	}

	// Clone ONLY the winning summary.
	summaries := store.WholeFileCoverageSummaries([]string{newestWinnerID})
	if len(summaries) != 1 {
		t.Fatalf("expected 1 cloned winning summary, got %d", len(summaries))
	}
	win := summaries[newestWinnerID]
	if win.MeanDepth == nil || math.Abs(*win.MeanDepth-42.5) > 1e-6 || len(win.Chromosomes) != 1 {
		t.Fatalf("unexpected winning summary: %+v", win)
	}
}

func TestPendingToDurableCoverageHandoffDoesNotLoseReceiptOrCloneUnrelated(t *testing.T) {
	t.Parallel()
	mgr, err := NewManager(ManagerOptions{StateDir: t.TempDir()})
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	defer func() { _ = mgr.Close(context.Background()) }()

	targetPath := filepath.Join(t.TempDir(), "visible.cram")
	const targetSize int64 = 555666777
	const targetMtime = "2026-04-12T10:00:00+00:00"
	const targetJobID = "30000000-0000-4000-8000-000000000001"
	const targetFP = "wgse-fp1:0000000000000000000000000000000000000000000000000000000000000abc"

	makeCovRecord := func(id, path, fp string, depth float64) *JobRecord {
		t.Helper()
		raw := fmt.Sprintf(`{
			"schema": "wgsextract.job/1",
			"id": %q,
			"op": "info/calculate-coverage",
			"kind": "job",
			"status": "succeeded",
			"created": "2026-04-12T10:00:00+00:00",
			"finished": "2026-04-12T10:05:00+00:00",
			"params": {"input": %q},
			"result": {
				"status": "ok",
				"inputs": [{
					"role": "input",
					"kind": "cram",
					"path": %q,
					"exists": true,
					"size_bytes": %d,
					"mtime": %q,
					"fingerprint": %q
				}],
				"metrics": {"ard_mapped": %.1f, "reads_mapped_pct": 99.1},
				"details": {
					"refined_ns": true,
					"depth_method": "mapped reads x mean read length / effective genome length",
					"chromosomes": [{"Seq Name": "chr1", "Map ARD": "%.1f", "# Segs Map": 1000}]
				}
			}
		}`, id, path, path, targetSize, targetMtime, fp, depth, depth)
		return decodeJobRecordFromJSON(t, raw)
	}

	targetRec := makeCovRecord(targetJobID, targetPath, targetFP, 33.4)
	unrelatedDir := t.TempDir()

	// Seed 40 unrelated pending coverage records alongside the single target pending record.
	mgr.mu.Lock()
	for i := 0; i < 40; i++ {
		uid := fmt.Sprintf("40000000-0000-4000-8000-%012d", i)
		upath := filepath.Join(unrelatedDir, fmt.Sprintf("other-%02d.cram", i))
		ufp := fmt.Sprintf("wgse-fp1:%064x", i+1)
		mgr.setUnsavedLocked(makeCovRecord(uid, upath, ufp, 19.0))
	}
	mgr.setUnsavedLocked(targetRec)
	// Simulate an unrelated non-coverage pending record whose nil Result would prove
	// no full-map JobRecord.Clone/Extract scan runs during indexed lookup.
	if len(mgr.unsavedCoverage) != 41 {
		mgr.mu.Unlock()
		t.Fatalf("expected 41 indexed pending coverage receipts, got %d", len(mgr.unsavedCoverage))
	}
	mgr.mu.Unlock()

	// 1. Indexed lookup for an unrelated missing target touches ZERO pending receipts
	// (mtimeMatches is never invoked for any of the 41 pending records).
	missChecks := 0
	missingCands := mgr.MatchWholeFileCoverageCandidates(
		[]CoverageQueryTarget{{
			Key:       "other-missing",
			Path:      filepath.Join(t.TempDir(), "absent.cram"),
			SizeBytes: targetSize,
		}},
		func(_, _ int64) bool {
			missChecks++
			return true
		},
		8,
	)
	if len(missingCands) != 0 {
		t.Fatalf("expected 0 candidates for absent target, got %+v", missingCands)
	}
	if missChecks != 0 {
		t.Fatalf("indexed pending lookup visited %d unrelated receipts, want 0", missChecks)
	}

	// 2. Simulate the pending-to-durable handoff occurring right between the pending
	// snapshot and the durable history query at an UNCHANGED finishedGen epoch.
	genBefore := mgr.FinishedGeneration()
	handoffRan := false
	mgr.mu.Lock()
	mgr.onAfterPendingCoverageSnapshot = func() {
		handoffRan = true
		mgr.persistFinished(targetRec)
	}
	mgr.mu.Unlock()

	matchChecks := 0
	candsByKey := mgr.MatchWholeFileCoverageCandidates(
		[]CoverageQueryTarget{{
			Key:       "file-visible",
			Path:      targetPath,
			SizeBytes: targetSize,
		}},
		func(_, _ int64) bool {
			matchChecks++
			return true
		},
		8,
	)
	mgr.mu.Lock()
	mgr.onAfterPendingCoverageSnapshot = nil
	_, stillUnsaved := mgr.unsaved[targetJobID]
	_, stillIndexed := mgr.unsavedCoverage[targetJobID]
	mgr.mu.Unlock()

	if !handoffRan {
		t.Fatalf("expected pending-to-durable handoff hook to execute")
	}
	if stillUnsaved || stillIndexed {
		t.Fatalf("expected %s to be removed from pending state after save (unsaved=%v indexed=%v)", targetJobID, stillUnsaved, stillIndexed)
	}
	if genAfter := mgr.FinishedGeneration(); genAfter != genBefore {
		t.Fatalf("expected finishedGen unchanged on ordinary save without pruning (%d -> %d)", genBefore, genAfter)
	}
	// mtimeMatches should run at most twice (once on pending bucket, once on durable bucket),
	// never across the 40 unrelated receipts.
	if matchChecks < 1 || matchChecks > 2 {
		t.Fatalf("expected 1..2 targeted mtime checks across handoff, got %d", matchChecks)
	}
	cands := candsByKey["file-visible"]
	if len(cands) != 1 {
		t.Fatalf("expected 1 deduplicated candidate across handoff, got %d (%+v)", len(cands), cands)
	}
	if cands[0].JobID != targetJobID || cands[0].Fingerprint != targetFP {
		t.Fatalf("unexpected candidate after handoff: %+v", cands[0])
	}

	// 3. WholeFileCoverageSummaries still resolves the winning summary from durable history
	// after the pending entry was removed.
	summaries := mgr.WholeFileCoverageSummaries([]string{targetJobID})
	win, ok := summaries[targetJobID]
	if !ok || win.MeanDepth == nil || math.Abs(*win.MeanDepth-33.4) > 1e-6 {
		t.Fatalf("expected winning summary after handoff, got %+v", summaries)
	}
}
