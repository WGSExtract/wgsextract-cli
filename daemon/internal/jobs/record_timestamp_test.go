package jobs

import (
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

	start := time.Date(2026, 12, 16, 4, 5, 54, 250_000_000, time.UTC)
	finish := time.Date(2026, 12, 16, 4, 5, 54, 600_000_000, time.UTC)
	startStr := JobTimestamp(start)
	finishStr := JobTimestamp(finish)

	rec := &JobRecord{
		Schema:     RecordSchema,
		ID:         "job-exact-ns",
		Op:         "lineage/y",
		Kind:       KindJob,
		Params:     map[string]any{"input": "/tmp/a.vcf.gz"},
		Status:     StatusSucceeded,
		Created:    startStr,
		Started:    &startStr,
		StartedNs:  start.UnixNano(),
		Finished:   &finishStr,
		FinishedNs: finish.UnixNano(),
	}

	if err := SaveRecord(dir, rec); err != nil {
		t.Fatalf("SaveRecord: %v", err)
	}
	diskRaw, err := os.ReadFile(filepath.Join(dir, rec.ID+".json"))
	if err != nil {
		t.Fatalf("ReadFile: %v", err)
	}
	if !strings.Contains(string(diskRaw), `"started_ns"`) || !strings.Contains(string(diskRaw), `"finished_ns"`) {
		t.Fatalf("expected on-disk job record to persist started_ns and finished_ns, got: %s", string(diskRaw))
	}

	loaded, err := ReadRecord(filepath.Join(dir, rec.ID+".json"))
	if err != nil {
		t.Fatalf("ReadRecord: %v", err)
	}
	if loaded.StartedNs != start.UnixNano() || loaded.FinishedNs != finish.UnixNano() {
		t.Fatalf("round-trip ns mismatch: got (%d, %d), want (%d, %d)",
			loaded.StartedNs, loaded.FinishedNs, start.UnixNano(), finish.UnixNano())
	}

	snap := NewJobSnapshot(loaded, nil)
	if snap.StartedNs() != start.UnixNano() || snap.FinishedNs() != finish.UnixNano() {
		t.Fatalf("snapshot ns mismatch: got (%d, %d), want (%d, %d)",
			snap.StartedNs(), snap.FinishedNs(), start.UnixNano(), finish.UnixNano())
	}

	// Public HTTP projections must never serialize internal *_ns fields.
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
		if strings.Contains(string(raw), "started_ns") || strings.Contains(string(raw), "finished_ns") {
			t.Fatalf("wire projection %s leaked internal ns fields: %s", name, string(raw))
		}
	}

	// Legacy record without *_ns omits them when zero and loads with 0.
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
	if strings.Contains(string(legacyRaw), "started_ns") || strings.Contains(string(legacyRaw), "finished_ns") {
		t.Fatalf("expected zero started_ns/finished_ns to be omitted, got: %s", string(legacyRaw))
	}
}
