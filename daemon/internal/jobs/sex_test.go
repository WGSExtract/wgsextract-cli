package jobs

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestExtractCoverageReceiptSexEvidence(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

	rec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
		"op": "qc/coverage",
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
			"op": "qc/coverage",
			"kind": "job",
			"status": "succeeded",
			"created": "2026-04-12T00:00:00+00:00",
			"params": {"input": "/data/sample.bam", "quick": true},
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

func TestExtractSexReceiptRequiresFullSignatureAndRejectsChip(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

	// 1. Signed library/facts/detect-sex with observed Female (even when manual declaration was Male).
	detectRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-1111-4222-8333-444444444444",
		"op": "library/facts/detect-sex",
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
				"input_signature": {"size": 2048, "mtime_ns": 1775908800000000000, "ctime_ns": 1775908800000000000, "device": 1, "inode": 42, "fingerprint": "`+fp+`"},
				"observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium", "declared": false}
			}
		}
	}`)
	r := ExtractSexReceipt(detectRec, 0, false)
	if r == nil || r.InputSignature == nil {
		t.Fatalf("expected valid signed SexReceipt, got %+v", r)
	}
	if r.Evidence.Value != "Female" || r.Evidence.Confidence != "medium" || r.Evidence.Declared {
		t.Fatalf("unexpected evidence: %+v", r.Evidence)
	}

	// 2. Unsigned/legacy library/facts/detect-sex receipt MUST NOT be promoted.
	unsignedRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "aaaaaaaa-2222-4222-8333-444444444444",
		"op": "library/facts/detect-sex",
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
				"observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium"}
			}
		}
	}`)
	if ExtractSexReceipt(unsignedRec, 0, false) != nil {
		t.Fatalf("expected nil receipt when input_signature is missing")
	}

	// 3. Mismatched input_signature size is rejected.
	badSig := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "eeeeeeee-1111-4222-8333-444444444444",
		"op": "library/facts/detect-sex",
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

	// 4. microarray/identify --detailed is NEVER promoted to library sex evidence.
	chipRec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "bbbbbbbb-1111-4222-8333-444444444444",
		"op": "microarray/identify",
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
			"metrics": {"inferred_sex": "Male (XY)"},
			"details": {
				"inferred_sex": "Male (XY)",
				"input_signature": {"size": 2048, "mtime_ns": 1775908800000000000, "ctime_ns": 1775908800000000000, "device": 1, "inode": 42, "fingerprint": "`+fp+`"},
				"sequences": [{"name": "Y", "num_probes": 25, "nocalls": 0, "called": 25}]
			}
		}
	}`)
	if ExtractSexReceipt(chipRec, 0, false) != nil {
		t.Fatalf("expected nil receipt for microarray/identify --detailed (never promoted)")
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
	t.Cleanup(func() {
		if err := store.Close(); err != nil {
			t.Errorf("close history store: %v", err)
		}
	})

	inputPath := filepath.Join(t.TempDir(), "toni.txt")
	mtimeNs, _ := parseCoverageTimestampNs("2026-04-11T12:00:00+00:00")
	rec := decodeJobRecordFromJSON(t, `{
		"schema": "wgsextract.job/1",
		"id": "dddddddd-1111-4222-8333-444444444444",
		"op": "library/facts/detect-sex",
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
			"details": {
				"sex_inference_version": 8,
				"input_signature": {"size": 512, "mtime_ns": `+mustJSON(t, mtimeNs)+`, "ctime_ns": `+mustJSON(t, mtimeNs)+`, "device": 7, "inode": 99, "fingerprint": "`+fp+`"},
				"observed": {"value": "Female", "method": "microarray sex-chromosome markers", "confidence": "medium"}
			}
		}
	}`)
	if err := store.Save(rec); err != nil {
		t.Fatalf("store.Save: %v", err)
	}

	targets := []CoverageQueryTarget{{
		Key:              "file-1",
		Path:             inputPath,
		SizeBytes:        512,
		MtimeNs:          mtimeNs,
		CtimeNs:          mtimeNs,
		Device:           7,
		Inode:            "99",
		HasStampIdentity: true,
	}}
	cands := store.MatchSexCandidates(targets, nil, 8)
	if len(cands["file-1"]) != 1 || cands["file-1"][0].JobID != rec.ID || cands["file-1"][0].Fingerprint != fp {
		t.Fatalf("unexpected candidates: %+v", cands)
	}
	evs := store.SexEvidences([]string{rec.ID})
	if evs[rec.ID].Value != "Female" || evs[rec.ID].Confidence != "medium" {
		t.Fatalf("unexpected SexEvidences: %+v", evs)
	}

	// Mismatched inode must not match!
	wrongInode := targets
	wrongInode[0].Inode = "100"
	if got := store.MatchSexCandidates(wrongInode, nil, 8); len(got) != 0 {
		t.Fatalf("expected no match on mismatched inode, got %+v", got)
	}

	// A ReFS file ID must match in full; sharing either half isn't enough.
	const full = "34628818270977928999206914" // 0x1ca4f0<<64 | 2
	receipt := ExtractSexReceipt(rec, 0, false)
	receipt.InputSignature.Inode = full
	authPaths := map[string]struct{}{normCoveragePath(inputPath): {}}
	target := targets[0]
	for inode, want := range map[json.Number]bool{
		full: true, "2": false, "34628836717722002708758530": false, "34628818270977928999206915": false, "": false,
	} {
		target.Inode = inode
		if got := sexReceiptMatchesTarget(receipt, target, authPaths, nil); got != want {
			t.Errorf("inode %q matched = %v, want %v", inode, got, want)
		}
	}
	target.Inode, target.HasStampIdentity = full, false
	if sexReceiptMatchesTarget(receipt, target, authPaths, nil) {
		t.Error("a file without a complete ID matched")
	}
}

func TestReadRecordInRootRejectsTrailingJSON(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	jobID := "eeeeeeee-2222-4333-8444-555555555555"
	valid := `{"schema":"wgsextract.job/1","id":"` + jobID + `","op":"library/facts/detect-sex","kind":"job","status":"succeeded","created":"2026-04-12T00:00:00+00:00"}`
	if err := os.WriteFile(filepath.Join(dir, jobID+".json"), []byte(valid+` {"trailing": true}`), 0o600); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	if _, err := readRecordInRoot(root, jobID+".json"); err == nil {
		t.Fatalf("expected readRecordInRoot to reject trailing JSON data")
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
