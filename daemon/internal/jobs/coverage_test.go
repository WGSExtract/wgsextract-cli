package jobs

import (
	"encoding/json"
	"math"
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
