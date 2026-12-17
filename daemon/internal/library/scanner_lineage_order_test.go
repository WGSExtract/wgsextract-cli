package library

import (
	"testing"
	"time"
)

func TestLineageResultNewerOrder(t *testing.T) {
	t.Parallel()

	// Same wall-clock second with smaller UUID on newer job: FinishedSeq decides.
	older := LineageResult{
		JobID:       "ffffffff-0000-4000-8000-000000000001",
		Finished:    "2026-12-16T12:00:00+00:00",
		FinishedNs:  time.Date(2026, 12, 16, 12, 0, 0, 100_000_000, time.UTC).UnixNano(),
		FinishedSeq: 1,
	}
	newer := LineageResult{
		JobID:       "00000000-0000-4000-8000-000000000002",
		Finished:    "2026-12-16T12:00:00+00:00",
		FinishedNs:  time.Date(2026, 12, 16, 12, 0, 0, 400_000_000, time.UTC).UnixNano(),
		FinishedSeq: 2,
	}
	if !lineageResultNewer(newer, older) || lineageResultNewer(older, newer) {
		t.Fatalf("expected newer seq job to beat older seq job in same second")
	}

	// Backward wall-clock step: higher FinishedSeq still wins.
	postStep := LineageResult{
		JobID:       "00000000-0000-4000-8000-000000000001",
		Finished:    "2026-12-16T11:00:00+00:00",
		FinishedNs:  time.Date(2026, 12, 16, 11, 0, 0, 50_000_000, time.UTC).UnixNano(),
		FinishedSeq: 3,
	}
	if !lineageResultNewer(postStep, newer) || lineageResultNewer(newer, postStep) {
		t.Fatalf("expected higher FinishedSeq to win across backward wall-clock step")
	}

	// Legacy records without FinishedSeq fall back to FinishedNs then RFC3339 then JobID.
	legacyOld := LineageResult{
		JobID:    "ffffffff-0000-4000-8000-000000000001",
		Finished: "2026-12-16T12:00:00+00:00",
	}
	legacyNsNewer := LineageResult{
		JobID:      "00000000-0000-4000-8000-000000000002",
		Finished:   "2026-12-16T12:00:00+00:00",
		FinishedNs: time.Date(2026, 12, 16, 12, 0, 0, 250_000_000, time.UTC).UnixNano(),
	}
	if !lineageResultNewer(legacyNsNewer, legacyOld) || lineageResultNewer(legacyOld, legacyNsNewer) {
		t.Fatalf("expected legacy FinishedNs record to beat legacy whole-second record")
	}
}
