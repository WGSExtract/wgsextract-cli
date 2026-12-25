package library

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestSortedVCFCoverage(t *testing.T) {
	const header = "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
	const row = "1\t2\t.\tA\tG\t.\tPASS\t.\n"
	for _, scenario := range []string{
		"verified", "different owner", "newer record without fingerprints", "unreadable registry",
		"edited source", "edited copy", "unsampled edit", "large copy", "large unsorted source",
		"index directory", "index symlink", "stale index", "copy symlink",
	} {
		t.Run(scenario, func(t *testing.T) {
			root := realTempDir(t)
			dir := filepath.Join(root, "Alice")
			source := filepath.Join(dir, "calls.vcf")
			dest := filepath.Join(dir, "calls_sorted.vcf.gz")
			index := dest + ".tbi"
			registry := filepath.Join(realTempDir(t), "library.json")
			src := []byte(header + row)
			if scenario == "unsampled edit" || scenario == "large unsorted source" {
				src = append(src, bytes.Repeat([]byte(row), (8<<20)/len(row))...)
			}
			if scenario == "large unsorted source" {
				src = append(src, []byte("1\t1\t.\tA\tG\t.\tPASS\t.\n")...)
			}
			packed := makeBGZFBlock([]byte(header+row), true)
			if scenario == "large copy" {
				packed = bytes.Repeat(packed, fullFingerprintMax/len(packed)+1)
			}
			writeFile(t, source, src)
			writeFile(t, dest, packed)
			// Both ordinary names are taken: without coverage, keep the conflict.
			writeFile(t, source+".gz.tbi", []byte("occupied"))
			parent, err := confined.OpenDirNoFollow(dir)
			if err != nil {
				t.Fatal(err)
			}
			defer parent.Close()
			fingerprint := func(path string) string {
				t.Helper()
				fp, err := ComputeFingerprint(parent, filepath.Base(path))
				if err != nil || fp == "" {
					t.Fatalf("fingerprint of %s: %q, %v", path, fp, err)
				}
				return fp
			}
			job := LineageResult{
				JobID: "first", Op: "vcf/sort", FinishedSeq: 1,
				OutputPath: dest, SourcePaths: []string{source}, CompleteSources: true,
				SortInputFingerprint: fingerprint(source), SortOutputFingerprint: fingerprint(dest),
			}
			records := []LineageResult{job}
			link := func(path string) {
				t.Helper()
				target := filepath.Join(realTempDir(t), "outside")
				data, err := os.ReadFile(path)
				if err != nil {
					t.Fatal(err)
				}
				writeFile(t, target, data)
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(target, path); err != nil {
					t.Skipf("symlink unavailable: %v", err)
				}
			}
			switch scenario {
			case "unreadable registry":
				writeFile(t, registry, []byte("{"))
			case "newer record without fingerprints":
				newer := job
				newer.JobID, newer.FinishedSeq = "second", 2
				newer.SortInputFingerprint, newer.SortOutputFingerprint = "", ""
				records = []LineageResult{newer, job}
			case "edited source":
				writeFile(t, source, bytes.Replace(src, []byte("A\tG"), []byte("A\tC"), 1))
			case "edited copy":
				packed[4] ^= 1 // change only the gzip header's time, not the length or indexability
				writeFile(t, dest, packed)
			case "unsampled edit":
				pos := len(header) + ((2<<20)/len(row))*len(row) + len("1\t2\t.\tA\t")
				src[pos] = 'C'
				writeFile(t, source, src)
				if fingerprint(source) != job.SortInputFingerprint {
					t.Fatal("edit should be outside all three wgse-fp1 samples")
				}
			case "copy symlink":
				link(dest)
			}
			if scenario == "index directory" {
				if err := os.Mkdir(index, 0o755); err != nil {
					t.Fatal(err)
				}
			} else {
				writeFile(t, index, []byte("idx"))
			}
			if scenario == "index symlink" {
				link(index)
			}
			if scenario == "stale index" {
				if err := os.Chtimes(index, time.Unix(1, 0), time.Unix(1, 0)); err != nil {
					t.Fatal(err)
				}
			}
			svc := NewService(Options{AllowedRoots: []string{root}, RegistryPath: registry})
			opts := SnapshotOptions{IncludeUnlisted: true, LineageLookup: func(context.Context) []LineageResult { return records }}
			snap, err := svc.Snapshot(t.Context(), opts)
			if err != nil {
				t.Fatal(err)
			}
			if scenario == "different owner" {
				// Change the registry assignment without moving either file on disk.
				alice := findPersonByName(t, snap, "Alice")
				copyID := findFileByName(t, alice.Files, filepath.Base(dest)).ID
				_, err = svc.MoveFilePerson(t.Context(), copyID, MoveFilePersonRequest{Version: snap.Version, Name: "Bob"})
				if err != nil {
					t.Fatal(err)
				}
				snap, err = svc.Snapshot(t.Context(), opts)
				if err != nil {
					t.Fatal(err)
				}
				findFileByName(t, findPersonByName(t, snap, "Bob").Files, filepath.Base(dest))
			}
			files := findPersonByName(t, snap, "Alice").Files
			plain := findFileByName(t, files, filepath.Base(source))
			if scenario == "newer record without fingerprints" && findFileByName(t, files, filepath.Base(dest)).Job != "second" {
				t.Fatal("expected the newer lineage record to win")
			}
			if scenario == "unsampled edit" || scenario == "large copy" || scenario == "large unsorted source" {
				if plain.Readiness == nil || plain.Readiness.IndexBlocker != sortedVCFCopyTooLargeMessage {
					t.Fatalf("missing size guidance: %+v", plain.Readiness)
				}
			}
			stamps := svc.SortedVCFStamps(t.Context(), source, []string{root}, opts)
			if scenario == "verified" {
				if plain.Readiness == nil || plain.CompressedCopyID != findFileByName(t, files, filepath.Base(dest)).ID || plain.Readiness.IndexBlocker != "" || len(plain.Readiness.Repairs) != 0 || len(stamps) != 3 {
					t.Fatalf("missing coverage: %+v, %+v, %v", plain, plain.Readiness, stamps)
				}
				if svc.SortedVCFStamps(t.Context(), source, []string{source}, opts) != nil {
					t.Fatal("a source-only grant must not authorize siblings")
				}
			} else if plain.Readiness == nil || plain.CompressedCopyID != "" || stamps != nil || plain.Readiness.IndexBlocker == "" {
				t.Fatalf("expected no coverage: %+v, %+v, %v", plain, plain.Readiness, stamps)
			}
		})
	}
}
