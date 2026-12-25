package jobs

import (
	"os"
	"path/filepath"
	"testing"
)

// Saved records hold st_ino exactly as Python wrote it: up to 128 bits on ReFS (#2995).
func TestSexReceiptReadsEveryPythonFileID(t *testing.T) {
	t.Parallel()
	const fp = "wgse-fp1:2222222222222222222222222222222222222222222222222222222222222222"
	for inode, accepted := range map[string]bool{
		"42":                         true,
		"9007199254740993":           true, // 2^53+1: must not pass through float64
		"9223372036854775809":        true, // high-bit NTFS
		"21510803604584929268072516": true, // ReFS
		"340282366920938463463374607431768211455": true,  // 2^128-1
		"340282366920938463463374607431768211456": false, // 2^128
		"-1":     false,
		"1.5":    false,
		"1e3":    false,
		"null":   false,
		`"42"`:   false,
		"[42]":   false,
		"9.0e18": false,
	} {
		const id = "dddddddd-2995-4222-8333-444444444444"
		dir := t.TempDir()
		raw := `{
			"schema": "wgsextract.job/1", "id": "` + id + `", "op": "library/facts/detect-sex", "kind": "job",
			"status": "succeeded", "created": "2026-04-12T00:00:00+00:00", "params": {"input": "/data/kit.txt"},
			"result": {
				"status": "ok",
				"inputs": [{
					"role": "input", "kind": "txt", "path": "/data/kit.txt", "exists": true, "size_bytes": 512,
					"mtime": "2026-04-11T12:00:00+00:00", "fingerprint": "` + fp + `"
				}],
				"metrics": {"sex": "Female", "sex_method": "microarray sex-chromosome markers", "sex_confidence": "medium", "declared": false},
				"details": {
					"sex_inference_version": 8,
					"input_signature": {"size": 512, "mtime_ns": 1, "ctime_ns": 2, "device": 14007595053694415887, "inode": ` + inode + `, "fingerprint": "` + fp + `"}
				}
			}
		}`
		if err := os.WriteFile(filepath.Join(dir, id+".json"), []byte(raw), 0o600); err != nil {
			t.Fatal(err)
		}
		root, err := os.OpenRoot(dir)
		if err != nil {
			t.Fatal(err)
		}
		rec, err := readRecordInRoot(root, id+".json")
		_ = root.Close()
		if err != nil {
			t.Fatalf("inode %s: %v", inode, err)
		}
		if got := ExtractSexReceipt(rec, 0, false) != nil; got != accepted {
			t.Errorf("inode %s: receipt accepted = %v, want %v", inode, got, accepted)
		}
	}
}
