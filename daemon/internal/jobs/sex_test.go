package jobs

import (
	"encoding/json"
	"path/filepath"
	"testing"
)

func TestExtractCoverageReceiptSexEvidence(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

	// 1. Valid whole-file coverage receipt with Male/high sex evidence (v7).
	rec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
		"op": "info/calculate-coverage",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:05:00+00:00",
		"params": {"input": "/data/byron.cram"},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "cram", "path": "/data/byron.cram",
				"exists": true, "size_bytes": 4096,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {
				"ard_mapped": 33.2,
				"sex": "Male",
				"sex_method": "GRCh37/38 sampled non-PAR depth / autosomal depth (screening)",
				"sex_confidence": "high"
			},
			"details": {
				"sex_call": ["Male", "GRCh37/38 sampled non-PAR depth / autosomal depth (screening)", "high"],
				"sex_inference_version": 7
			}
		}
	}`)
	receipt := ExtractCoverageReceipt(rec, 100, false)
	if receipt == nil || receipt.Summary.SexEvidence == nil {
		t.Fatalf("expected coverage receipt with SexEvidence, got %+v", receipt)
	}
	if receipt.Summary.SexEvidence.Value != "Male" || receipt.Summary.SexEvidence.Confidence != "high" || receipt.Summary.SexEvidence.Declared {
		t.Fatalf("unexpected SexEvidence: %+v", receipt.Summary.SexEvidence)
	}

	// 2. Reject Unknown, low confidence, stale version (<7), and conflicting metrics vs details.sex_call.
	cases := []struct {
		name    string
		metrics string
		details string
	}{
		{
			name:    "unknown",
			metrics: `{"ard_mapped": 30, "sex": "Unknown", "sex_method": "thin", "sex_confidence": "high"}`,
			details: `{"sex_call": ["Unknown", "thin", "high"], "sex_inference_version": 8}`,
		},
		{
			name:    "low-confidence",
			metrics: `{"ard_mapped": 30, "sex": "Female", "sex_method": "chrX/chrY depth", "sex_confidence": "low"}`,
			details: `{"sex_call": ["Female", "chrX/chrY depth", "low"], "sex_inference_version": 8}`,
		},
		{
			name:    "stale-version",
			metrics: `{"ard_mapped": 30, "sex": "Female", "sex_method": "legacy", "sex_confidence": "high"}`,
			details: `{"sex_call": ["Female", "legacy", "high"], "sex_inference_version": 6}`,
		},
		{
			name:    "conflicting-sex",
			metrics: `{"ard_mapped": 30, "sex": "Male", "sex_confidence": "high"}`,
			details: `{"sex_call": ["Female", "chrX/chrY depth", "high"], "sex_inference_version": 8}`,
		},
	}
	for _, tc := range cases {
		rec := decodeJobRecordFromJSON(t, `{
			"schema": "wgsextract.job/1",
			"id": "11111111-bbbb-4ccc-8ddd-eeeeeeeeeeee",
			"op": "info/coverage-sample",
			"kind": "job",
			"status": "succeeded",
			"created": "2026-04-12T00:00:00+00:00",
			"params": {"input": "/data/sample.bam"},
			"result": {
				"status": "ok",
				"inputs": [{
					"role": "input", "kind": "bam", "path": "/data/sample.bam",
					"exists": true, "size_bytes": 4096,
					"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
				}],
				"metrics": `+tc.metrics+`,
				"details": `+tc.details+`
			}
		}`)
		got := ExtractCoverageReceipt(rec, 0, false)
		if got == nil {
			t.Fatalf("%s: expected coverage receipt, got nil", tc.name)
		}
		if got.Summary.SexEvidence != nil {
			t.Fatalf("%s: expected nil SexEvidence, got %+v", tc.name, got.Summary.SexEvidence)
		}
	}
}

func TestExtractSexReceiptDetectSexAndChipDetailed(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

	// 1. sample/detect-sex with observed Female (even when manual declaration was Male).
	detectRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-1111-4222-8333-444444444444",
		"op": "sample/detect-sex",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:00:01+00:00",
		"params": {"input": "/data/toni.txt", "raw": true},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "txt", "path": "/data/toni.txt",
				"exists": true, "size_bytes": 2048,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {
				"sex": "Male", "sex_method": "declared", "sex_confidence": "high", "declared": true,
				"observed_sex": "Female", "observed_sex_method": "microarray sex-chromosome markers", "observed_sex_confidence": "medium"
			},
			"details": {
				"sex_inference_version": 8,
				"observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium", "declared": false}
			}
		}
	}`)
	r := ExtractSexReceipt(detectRec, 0, false)
	if r == nil {
		t.Fatalf("expected valid SexReceipt for sample/detect-sex")
	}
	if r.Evidence.Value != "Female" || r.Evidence.Confidence != "medium" || r.Evidence.Declared {
		t.Fatalf("unexpected evidence: %+v", r.Evidence)
	}

	// 2. info/chip --detailed with inferred_sex "Male (XY)" AND Y-probe corroboration.
	chipRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "bbbbbbbb-1111-4222-8333-444444444444",
		"op": "info/chip",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:00:02+00:00",
		"params": {"input": "/data/byron_23andme.txt", "detailed": true},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "txt", "path": "/data/byron_23andme.txt",
				"exists": true, "size_bytes": 2048,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {"inferred_sex": "Male (XY)"},
			"details": {
				"inferred_sex": "Male (XY)",
				"sequences": [{"name": "Y", "num_probes": 25, "nocalls": 2, "called": 23}]
			}
		}
	}`)
	cr := ExtractSexReceipt(chipRec, 0, false)
	if cr == nil || cr.Evidence.Value != "Male" || cr.Evidence.Method != microarraySexMethod || cr.Evidence.Confidence != "medium" {
		t.Fatalf("unexpected chip SexReceipt: %+v", cr)
	}

	// 2b. info/chip --detailed WITHOUT Y-probe corroboration must be rejected!
	uncorroboratedCases := []struct {
		name     string
		inferred string
		seqs     string
	}{
		{"missing-sequences", "Male (XY)", `[]`},
		{"zero-y-probes", "Female (XX)", `[{"name": "Y", "num_probes": 0, "nocalls": 0, "called": 0}]`},
		{"male-too-few-y", "Male (XY)", `[{"name": "Y", "num_probes": 25, "nocalls": 16, "called": 9}]`},
		{"female-has-y-calls", "Female (XX)", `[{"name": "Y", "num_probes": 25, "nocalls": 24, "called": 1}]`},
	}
	for _, tc := range uncorroboratedCases {
		badChip := decodeJobRecordFromJSON(t, `{
			"schema": "wgsextract.job/1",
			"id": "bbbbbbbb-2222-4222-8333-444444444444",
			"op": "info/chip",
			"kind": "job",
			"status": "succeeded",
			"created": "2026-04-12T00:00:00+00:00",
			"params": {"input": "/data/byron_23andme.txt", "detailed": true},
			"result": {
				"status": "ok",
				"inputs": [{
					"role": "input", "kind": "txt", "path": "/data/byron_23andme.txt",
					"exists": true, "size_bytes": 2048,
					"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
				}],
				"metrics": {"inferred_sex": "`+tc.inferred+`"},
				"details": {"inferred_sex": "`+tc.inferred+`", "sequences": `+tc.seqs+`}
			}
		}`)
		if ExtractSexReceipt(badChip, 0, false) != nil {
			t.Fatalf("%s: expected nil receipt without Y-probe corroboration", tc.name)
		}
	}

	// 2c. sample/detect-sex with mismatched input_signature fingerprint or size is rejected!
	badSig := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "eeeeeeee-1111-4222-8333-444444444444",
		"op": "sample/detect-sex",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"params": {"input": "/data/toni.txt"},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "txt", "path": "/data/toni.txt",
				"exists": true, "size_bytes": 2048,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {"sex": "Female", "sex_method": "microarray sex-chromosome markers", "sex_confidence": "medium", "declared": false},
			"details": {
				"sex_inference_version": 8,
				"input_signature": {"size": 9999, "mtime_ns": 1, "ctime_ns": 2, "device": 3, "inode": 4, "fingerprint": "`+fp+`"},
				"observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium"}
			}
		}
	}`)
	if ExtractSexReceipt(badSig, 0, false) != nil {
		t.Fatalf("expected nil receipt when input_signature size mismatches source")
	}

	// 3. Non-detailed info/chip is ignored.
	chipSimple := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "cccccccc-1111-4222-8333-444444444444",
		"op": "info/chip",
		"kind": "query",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"params": {"input": "/data/byron_23andme.txt"},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "txt", "path": "/data/byron_23andme.txt",
				"exists": true, "size_bytes": 2048,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {"inferred_sex": "Male (XY)"}
		}
	}`)
	if ExtractSexReceipt(chipSimple, 0, false) != nil {
		t.Fatalf("expected nil receipt for non-detailed info/chip")
	}
}

func TestHistoryStoreAndManagerSexLookup(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:1111111111111111111111111111111111111111111111111111111111111111"
	dir := filepath.Join(t.TempDir(), "jobs")
	store, err := NewHistoryStore(dir, HistoryPolicy{MinJobs: 500, MaxBytes: 64 << 20, Explicit: true}, nil)
	if err != nil {
		t.Fatalf("NewHistoryStore: %v", err)
	}

	inputPath := filepath.Join(t.TempDir(), "toni.txt")
	rec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "dddddddd-1111-4222-8333-444444444444",
		"op": "sample/detect-sex",
		"kind": "job",
		"status": "succeeded",
		"created": "2026-04-12T00:00:00+00:00",
		"finished": "2026-04-12T00:00:05+00:00",
		"params": {"input": `+mustJSON(t, inputPath)+`},
		"result": {
			"status": "ok",
			"inputs": [{
				"role": "input", "kind": "txt", "path": `+mustJSON(t, inputPath)+`,
				"exists": true, "size_bytes": 512,
				"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "`+fp+`"
			}],
			"metrics": {"sex": "Female", "sex_method": "microarray sex-chromosome markers", "sex_confidence": "medium", "declared": false},
			"details": {"sex_inference_version": 8, "observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium"}}
		}
	}`)
	if err := store.Save(rec); err != nil {
		t.Fatalf("store.Save: %v", err)
	}

	mtimeNs, _ := parseCoverageTimestampNs("2026-04-11T12:00:00+00:00")
	targets := []CoverageQueryTarget{{Key: "file-1", Path: inputPath, SizeBytes: 512, MtimeNs: mtimeNs}}
	cands := store.MatchSexCandidates(targets, func(a, b int64) bool { return a == b }, 8)
	if len(cands["file-1"]) != 1 || cands["file-1"][0].JobID != rec.ID || cands["file-1"][0].Fingerprint != fp {
		t.Fatalf("unexpected candidates: %+v", cands)
	}
	evs := store.SexEvidences([]string{rec.ID})
	if evs[rec.ID].Value != "Female" || evs[rec.ID].Confidence != "medium" {
		t.Fatalf("unexpected SexEvidences: %+v", evs)
	}
}

func mustJSON(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}
