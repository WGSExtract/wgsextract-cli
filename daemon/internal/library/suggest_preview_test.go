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
	// When traversal truncates at the 1,000-entry budget, unvisited catalogs cannot be ruled
	// out, so unverified candidates MUST be withheld while Truncated=true is reported.
	if totalReturned != 0 {
		t.Fatalf("expected 0 returned VCFs when truncated at 1,000-entry budget, got %d", totalReturned)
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

// Regression test for Astra Round-2 Finding 2 (P1): SuggestPreviewSnapshot MUST discover
// catalogs under a separately configured MyGenomesRoot so cross-folder hidden records
// withhold VCFs in AllowedRoots (without emitting files outside AllowedRoots).
func TestSuggestPreviewSnapshotIncludesSeparateMyGenomesRootCatalog(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	mgRoot := filepath.Join(tmp, "mygenomes")
	aliceDir := filepath.Join(libRoot, "Alice")
	bobMGDir := filepath.Join(mgRoot, "Bob")
	for _, d := range []string{aliceDir, bobMGDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	hiddenVCF := filepath.Join(aliceDir, "alice_hidden.vcf")
	visibleVCF := filepath.Join(aliceDir, "alice_visible.vcf")
	mgOnlyVCF := filepath.Join(bobMGDir, "bob_outside_allowed.vcf")
	for _, p := range []string{hiddenVCF, visibleVCF, mgOnlyVCF} {
		if err := os.WriteFile(p, vcfHeader, 0o600); err != nil {
			t.Fatal(err)
		}
	}

	// Catalog under separately configured MyGenomesRoot hides Alice/alice_hidden.vcf.
	bobTOML := fmt.Sprintf("name = \"Bob\"\n\n[[files]]\npath = %q\nrole = \"vcf\"\nhidden = true\n", hiddenVCF)
	if err := os.WriteFile(filepath.Join(bobMGDir, GenomeConfigFileName), []byte(bobTOML), 0o600); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots:  []string{libRoot},
		MyGenomesRoot: mgRoot,
		RegistryPath:  filepath.Join(tmp, "state", "library.json"),
	})

	preview, err := svc.SuggestPreviewSnapshot(context.Background())
	if err != nil {
		t.Fatalf("SuggestPreviewSnapshot: %v", err)
	}
	if preview.Truncated {
		t.Fatalf("expected preview.Truncated=false for complete small library, got true")
	}
	if len(preview.Unassigned) != 0 {
		t.Fatalf("expected 0 unassigned files, got %+v", preview.Unassigned)
	}
	var got []string
	for _, p := range preview.People {
		for _, f := range p.Files {
			got = append(got, f.Location)
		}
	}
	if len(got) != 1 || filepath.Clean(got[0]) != filepath.Clean(visibleVCF) {
		t.Fatalf("expected only visible VCF %q (hidden VCF and MyGenomes-only VCF excluded), got %v", visibleVCF, got)
	}
}

// Regression test for Astra Round-2 Finding 2 (P1): when the 1,000-entry budget truncates
// traversal before a sibling catalog (e.g. Bob/genome-config.toml) can be read,
// SuggestPreviewSnapshot MUST fail closed by withholding unverified candidates and setting Truncated=true.
func TestSuggestPreviewSnapshotWithholdsCandidatesWhenTruncatedBeforeSiblingCatalog(t *testing.T) {
	tmp := realTempDir(t)
	libRoot := filepath.Join(tmp, "library")
	aliceDir := filepath.Join(libRoot, "Alice")
	bobDir := filepath.Join(libRoot, "Bob")
	for _, d := range []string{aliceDir, bobDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	vcfHeader := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	aliceVCF := filepath.Join(aliceDir, "alice.vcf")
	if err := os.WriteFile(aliceVCF, vcfHeader, 0o600); err != nil {
		t.Fatal(err)
	}
	// Add > 1,000 entries inside Alice/ so BFS hits the 1,000-entry budget before visiting Bob/.
	for i := 0; i < 1010; i++ {
		p := filepath.Join(aliceDir, fmt.Sprintf("filler_%04d.txt", i))
		if err := os.WriteFile(p, []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// Bob's sibling catalog hides ../Alice/alice.vcf, but BFS will truncate before reaching Bob/.
	bobTOML := "name = \"Bob\"\n\n[[files]]\npath = \"../Alice/alice.vcf\"\nrole = \"vcf\"\nhidden = true\n"
	if err := os.WriteFile(filepath.Join(bobDir, GenomeConfigFileName), []byte(bobTOML), 0o600); err != nil {
		t.Fatal(err)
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
		t.Fatal("expected preview.Truncated=true when traversal stops before sibling catalog")
	}
	if preview.EntriesExamined > SuggestPreviewMaxEntries {
		t.Fatalf("expected EntriesExamined <= %d, got %d", SuggestPreviewMaxEntries, preview.EntriesExamined)
	}
	if len(preview.People) != 0 || len(preview.Unassigned) != 0 {
		t.Fatalf("truncated preview must withhold unverified candidates so hidden files cannot leak: people=%+v unassigned=%+v", preview.People, preview.Unassigned)
	}
}

// Regression test for Astra Round-2 Finding 3 (P1): SuggestPreviewSnapshot MUST classify
// storage locality BEFORE opening or traversing preview roots, nested mounts, and registry
// paths, skipping mounted network/cloud shares (e.g. NFS/SMB at /mnt/library) cleanly.
func TestSuggestPreviewSnapshotSkipsMountedNetworkStorageBeforeTraversal(t *testing.T) {
	t.Run("MountedNetworkRootSkippedBeforeTraversal", func(t *testing.T) {
		tmp := realTempDir(t)
		mntLib := filepath.Join(tmp, "mnt", "library")
		aliceDir := filepath.Join(mntLib, "Alice")
		if err := os.MkdirAll(aliceDir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(aliceDir, GenomeConfigFileName), []byte("name = \"Alice\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		// Simulate an NFS/SMB-mounted root like /mnt/library alongside the real temp path.
		simMnt := normalizeConfiguredPath("/mnt/library")
		var mu sync.Mutex
		var classified []string
		onlineChecks := 0
		svc := NewService(Options{
			AllowedRoots: []string{simMnt, mntLib},
			RegistryPath: filepath.Join(tmp, "state", "library.json"),
			ClassifyStoragePath: func(_ context.Context, p string) (string, error) {
				mu.Lock()
				classified = append(classified, p)
				mu.Unlock()
				clean := filepath.Clean(p)
				if clean == simMnt || isPathWithinRoot(clean, mntLib) {
					return "network", nil
				}
				return "", nil
			},
			IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
				mu.Lock()
				onlineChecks++
				mu.Unlock()
				return false, nil
			},
		})

		preview, err := svc.SuggestPreviewSnapshot(context.Background())
		if err != nil {
			t.Fatalf("SuggestPreviewSnapshot: %v", err)
		}
		if !preview.Truncated {
			t.Fatal("expected preview.Truncated=true when mounted network roots are skipped")
		}
		if preview.EntriesExamined != 0 {
			t.Fatalf("mounted network roots must never be traversed, got EntriesExamined=%d", preview.EntriesExamined)
		}
		if len(preview.People) != 0 || len(preview.Unassigned) != 0 {
			t.Fatalf("expected 0 candidates from skipped network roots, got people=%+v unassigned=%+v", preview.People, preview.Unassigned)
		}
		mu.Lock()
		gotOnline := onlineChecks
		gotClassified := append([]string(nil), classified...)
		mu.Unlock()
		if gotOnline != 0 {
			t.Fatalf("mounted network roots must not trigger file/catalog inspection, got %d online checks", gotOnline)
		}
		sawMntLib := false
		for _, p := range gotClassified {
			if filepath.Clean(p) == simMnt {
				sawMntLib = true
			}
		}
		if !sawMntLib {
			t.Fatalf("expected storage classifier to inspect %q before traversal, classified=%v", simMnt, gotClassified)
		}
	})

	t.Run("NestedNetworkMountSkippedWithoutTouchingMount", func(t *testing.T) {
		tmp := realTempDir(t)
		libRoot := filepath.Join(tmp, "library")
		localAlice := filepath.Join(libRoot, "Alice")
		nestedNet := filepath.Join(libRoot, "NetShare")
		for _, d := range []string{localAlice, nestedNet} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}
		localVCF := filepath.Join(localAlice, "alice.vcf")
		if err := os.WriteFile(localVCF, []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(nestedNet, "remote.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(nestedNet, GenomeConfigFileName), []byte("name = \"Net\"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		// Lock down nestedNet permissions on non-root Unix to prove it is never opened/read.
		if runtime.GOOS != "windows" && os.Geteuid() != 0 {
			if err := os.Chmod(nestedNet, 0o000); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(nestedNet, 0o755) })
		}

		var mu sync.Mutex
		var inspected []string
		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: filepath.Join(tmp, "state", "library.json"),
			ClassifyStoragePath: func(_ context.Context, p string) (string, error) {
				if isPathWithinRoot(filepath.Clean(p), nestedNet) {
					return "network", nil
				}
				return "", nil
			},
			IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
				mu.Lock()
				inspected = append(inspected, p)
				mu.Unlock()
				return false, nil
			},
		})

		preview, err := svc.SuggestPreviewSnapshot(context.Background())
		if err != nil {
			t.Fatalf("SuggestPreviewSnapshot: %v", err)
		}
		if !preview.Truncated {
			t.Fatal("expected preview.Truncated=true when nested network mount is skipped")
		}
		if len(preview.People) != 1 || len(preview.People[0].Files) != 1 || filepath.Clean(preview.People[0].Files[0].Location) != filepath.Clean(localVCF) {
			t.Fatalf("expected only local Alice VCF, got people=%+v unassigned=%+v", preview.People, preview.Unassigned)
		}
		mu.Lock()
		gotInspected := append([]string(nil), inspected...)
		mu.Unlock()
		for _, p := range gotInspected {
			if isPathWithinRoot(filepath.Clean(p), nestedNet) {
				t.Fatalf("nested network mount %q must never be inspected: inspected=%v", nestedNet, gotInspected)
			}
		}
	})

	t.Run("MountedNetworkRegistrySkippedAndFailsClosed", func(t *testing.T) {
		tmp := realTempDir(t)
		libRoot := filepath.Join(tmp, "library")
		aliceDir := filepath.Join(libRoot, "Alice")
		netState := filepath.Join(tmp, "mnt", "state")
		for _, d := range []string{aliceDir, netState} {
			if err := os.MkdirAll(d, 0o755); err != nil {
				t.Fatal(err)
			}
		}
		if err := os.WriteFile(filepath.Join(aliceDir, "alice.vcf"), []byte("##fileformat=VCFv4.2\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		regPath := filepath.Join(netState, "library.json")
		if err := os.WriteFile(regPath, []byte(`{"visibility":{}}`), 0o600); err != nil {
			t.Fatal(err)
		}
		if runtime.GOOS != "windows" && os.Geteuid() != 0 {
			if err := os.Chmod(regPath, 0o000); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { _ = os.Chmod(regPath, 0o600) })
		}

		onlineChecks := 0
		svc := NewService(Options{
			AllowedRoots: []string{libRoot},
			RegistryPath: regPath,
			ClassifyStoragePath: func(_ context.Context, p string) (string, error) {
				if isPathWithinRoot(filepath.Clean(p), netState) {
					return "network", nil
				}
				return "", nil
			},
			IsOnlineOnlyPath: func(_ context.Context, _ string) (bool, error) {
				onlineChecks++
				return false, nil
			},
		})

		preview, err := svc.SuggestPreviewSnapshot(context.Background())
		if err != nil {
			t.Fatalf("SuggestPreviewSnapshot: %v", err)
		}
		if !preview.Truncated {
			t.Fatal("expected preview.Truncated=true when registry is on network storage")
		}
		if preview.EntriesExamined != 0 || len(preview.People) != 0 || len(preview.Unassigned) != 0 {
			t.Fatalf("network registry must fail closed without traversing or emitting candidates: %+v", preview)
		}
		if onlineChecks != 0 {
			t.Fatalf("network registry must never be inspected/opened, got %d online checks", onlineChecks)
		}
	})
}
