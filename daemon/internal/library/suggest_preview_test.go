package library

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
)

// Regression test for Astra Finding 3 (P1): library suggestion preview scan MUST enforce
// the documented 1,000-entry bound and never fall back to the 20,000-entry desktop snapshot.
func TestSuggestPreviewSnapshotEnforces1000EntryBound(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	for i := 0; i < 1050; i++ {
		name := fmt.Sprintf("sample_%04d.vcf", i)
		if err := os.WriteFile(filepath.Join(aliceDir, name), vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
	}

	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: filepath.Join(tmp, "state", "library.json"),
	})

	preview, err := svc.SuggestPreviewSnapshot(context.Background())
	if err != nil {
		t.Fatalf("SuggestPreviewSnapshot: %v", err)
	}
	if !preview.Truncated {
		t.Fatal("expected preview.Truncated=true when directory exceeds 1,000 entries")
	}
	if preview.EntriesExamined > SuggestPreviewMaxEntries {
		t.Fatalf("expected EntriesExamined <= %d, got %d", SuggestPreviewMaxEntries, preview.EntriesExamined)
	}
	if preview.EntriesExamined != SuggestPreviewMaxEntries {
		t.Fatalf("expected EntriesExamined == %d, got %d", SuggestPreviewMaxEntries, preview.EntriesExamined)
	}

	totalReturned := len(preview.Unassigned)
	for _, p := range preview.People {
		totalReturned += len(p.Files)
	}
	if totalReturned > SuggestPreviewMaxEntries {
		t.Fatalf("expected at most %d returned VCFs, got %d", SuggestPreviewMaxEntries, totalReturned)
	}
	// libRoot had 1 entry ("Alice"), leaving 999 entries inside Alice/ within the 1,000-entry budget.
	if totalReturned != SuggestPreviewMaxEntries-1 {
		t.Fatalf("expected %d returned VCFs (1 dir + 999 files = 1000 entries), got %d", SuggestPreviewMaxEntries-1, totalReturned)
	}

	stats := svc.Stats()
	if stats.SnapshotHits != 0 || stats.SnapshotMisses != 0 || stats.HeaderCacheHits != 0 || stats.HeaderCacheMisses != 0 {
		t.Fatalf("SuggestPreviewSnapshot must not trigger full snapshots or HTS header inspection: stats=%+v", stats)
	}
}

// Regression test for Astra Finding 3 (P1): library suggestion preview scan MUST only emit
// small (<= 4 MiB) local VCF files and MUST skip non-VCF files without opening them for
// HTS/content inspection.
func TestSuggestPreviewSnapshotSkipsNonVCFAndOversizedAndOnlineOnlyWithoutOpening(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	smallVCF := filepath.Join(aliceDir, "small.vcf")
	smallVCFGZ := filepath.Join(aliceDir, "small.vcf.gz")
	onlineVCF := filepath.Join(aliceDir, "online.vcf")
	hugeVCF := filepath.Join(aliceDir, "huge.vcf")

	if err := os.WriteFile(smallVCF, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(smallVCFGZ, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(onlineVCF, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	// Create an oversized (> 4 MiB) sparse VCF file.
	fh, err := os.OpenFile(hugeVCF, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if err := fh.Truncate(SuggestPreviewMaxFileBytes + 1); err != nil {
		_ = fh.Close()
		t.Fatal(err)
	}
	if err := fh.Close(); err != nil {
		t.Fatal(err)
	}

	nonVCFNames := []string{
		"reads.bam",
		"reads.cram",
		"reads.fastq.gz",
		"calls.g.vcf.gz",
		"raw_kit.txt",
		"vendor_kit.zip",
		"notes.csv",
	}
	for _, name := range nonVCFNames {
		p := filepath.Join(aliceDir, name)
		if err := os.WriteFile(p, []byte("not-a-vcf-and-must-not-be-opened"), 0o600); err != nil {
			t.Fatal(err)
		}
		if runtime.GOOS != "windows" && os.Geteuid() != 0 {
			if err := os.Chmod(p, 0o000); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(p, 0o600) })
		}
	}
	if runtime.GOOS != "windows" && os.Geteuid() != 0 {
		if err := os.Chmod(hugeVCF, 0o000); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.Chmod(hugeVCF, 0o600) })
	}

	var mu sync.Mutex
	var checkedPaths []string
	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		RegistryPath: filepath.Join(tmp, "state", "library.json"),
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			mu.Lock()
			checkedPaths = append(checkedPaths, p)
			mu.Unlock()
			return filepath.Clean(p) == filepath.Clean(onlineVCF), nil
		},
	})

	preview, err := svc.SuggestPreviewSnapshot(context.Background())
	if err != nil {
		t.Fatalf("SuggestPreviewSnapshot: %v", err)
	}

	// Visible oversized VCF (> 4 MiB) must be omitted and mark Truncated=true so Python sets incomplete=true.
	if !preview.Truncated {
		t.Fatal("expected preview.Truncated=true because huge.vcf exceeds 4 MiB")
	}
	if len(preview.Unassigned) != 0 {
		t.Fatalf("expected 0 unassigned files, got %+v", preview.Unassigned)
	}
	if len(preview.People) != 1 {
		t.Fatalf("expected 1 person (Alice), got %+v", preview.People)
	}
	gotNames := make([]string, 0, len(preview.People[0].Files))
	for _, f := range preview.People[0].Files {
		if f.Kind != KindVCF {
			t.Fatalf("non-VCF file leaked into preview: %+v", f)
		}
		if f.SizeBytes > SuggestPreviewMaxFileBytes {
			t.Fatalf("oversized VCF leaked into preview: %+v", f)
		}
		gotNames = append(gotNames, filepath.Base(f.Location))
	}
	if strings.Join(gotNames, ",") != "small.vcf,small.vcf.gz" {
		t.Fatalf("expected only [small.vcf, small.vcf.gz], got %v", gotNames)
	}

	mu.Lock()
	inspected := append([]string(nil), checkedPaths...)
	mu.Unlock()
	for _, p := range inspected {
		base := filepath.Base(p)
		for _, nonVCF := range nonVCFNames {
			if base == nonVCF {
				t.Fatalf("non-VCF file %q must be skipped before inspection/online checks; checked=%v", nonVCF, inspected)
			}
		}
	}

	stats := svc.Stats()
	if stats.HeaderCacheHits != 0 || stats.HeaderCacheMisses != 0 {
		t.Fatalf("SuggestPreviewSnapshot must never invoke HTS header inspection: stats=%+v", stats)
	}
	if stats.SnapshotHits != 0 || stats.SnapshotMisses != 0 {
		t.Fatalf("SuggestPreviewSnapshot must never invoke full Snapshot: stats=%+v", stats)
	}
}

func TestSuggestPreviewSnapshotHonorsCancelledContext(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	aliceDir := filepath.Join(libRoot, "Alice")
	if err := os.MkdirAll(aliceDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	called := false
	svc := NewService(Options{
		AllowedRoots: []string{libRoot},
		IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
			called = true
			return false, nil
		},
	})

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	preview, err := svc.SuggestPreviewSnapshot(ctx)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("expected context.Canceled, got preview=%+v err=%v", preview, err)
	}
	if called {
		t.Fatal("cancelled SuggestPreviewSnapshot must stop before scanning any files")
	}
}
