package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func makeBGZFBlock(data []byte, includeEOF bool) []byte {
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	// Write BGZF BC extra subfield (6 bytes: 'B', 'C', len=2, bsize placeholder).
	gz.Header.Extra = []byte{'B', 'C', 2, 0, 0, 0}
	_, _ = gz.Write(data)
	_ = gz.Close()
	out := buf.Bytes()
	if includeEOF {
		out = append(out, bgzfEOFMarker...)
	}
	return out
}

func makePlainGzip(data []byte) []byte {
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	_, _ = gz.Write(data)
	_ = gz.Close()
	return buf.Bytes()
}

func TestVCFReadinessQuickCompressQuickSortAndConflicts(t *testing.T) {
	root := realTempDir(t)
	sample := filepath.Join(root, "Alice")
	if err := os.MkdirAll(sample, 0o755); err != nil {
		t.Fatal(err)
	}

	simpleVCF := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n"
	unsortedVCF := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n##contig=<ID=2,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t10\t.\tA\tG\t.\tPASS\t.\n1\t2\t.\tA\tT\t.\tPASS\t.\n"

	// 1. Plain sorted VCF -> quick_compress + repair hint
	callsPath := filepath.Join(sample, "calls.vcf")
	if err := os.WriteFile(callsPath, []byte(simpleVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	// 2. Ordinary gzip sorted VCF -> quick_compress + repair hint
	ordPath := filepath.Join(sample, "ordinary.vcf.gz")
	if err := os.WriteFile(ordPath, makePlainGzip([]byte(simpleVCF)), 0o644); err != nil {
		t.Fatal(err)
	}
	// 3. Plain VCF with exact BGZF copy -> compressed_copy_id set, no quick_compress or index_blocker
	existPath := filepath.Join(sample, "existing.vcf")
	if err := os.WriteFile(existPath, []byte(simpleVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sample, "existing.vcf.gz"), makeBGZFBlock([]byte(simpleVCF), true), 0o644); err != nil {
		t.Fatal(err)
	}
	// 4. Plain VCF with different BGZF copy -> index_blocker mentions already exists
	diffPath := filepath.Join(sample, "different.vcf")
	if err := os.WriteFile(diffPath, []byte(strings.ReplaceAll(simpleVCF, "A\tG", "A\tT")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sample, "different.vcf.gz"), makeBGZFBlock([]byte(simpleVCF), true), 0o644); err != nil {
		t.Fatal(err)
	}
	// 5. Unsorted plain VCF -> coordinate_sorted=false, quick_sort=true, vcf/sort repair
	unsortedPath := filepath.Join(sample, "unsorted.vcf")
	if err := os.WriteFile(unsortedPath, []byte(unsortedVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	// 6. Unsorted plain VCF with an identical BGZF copy -> the copy is unsorted too, so keep the sort repair (#2888)
	unsortedCopyPath := filepath.Join(sample, "unsortedcopy.vcf")
	if err := os.WriteFile(unsortedCopyPath, []byte(unsortedVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sample, "unsortedcopy.vcf.gz"), makeBGZFBlock([]byte(unsortedVCF), true), 0o644); err != nil {
		t.Fatal(err)
	}
	// 7. Empty and fragment VCFs -> variant_problem, status=needs_fix, no repairs
	if err := os.WriteFile(filepath.Join(sample, "empty.vcf.gz"), nil, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sample, "fragment.vcf"), []byte("##contig=<ID=1,length=1000>\n1\t2\t.\tA\tG\t.\tPASS\t.\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(realTempDir(t), "library.json"),
	})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if len(snap.People) != 1 {
		t.Fatalf("expected 1 person, got %d", len(snap.People))
	}
	byName := make(map[string]LibraryFile)
	for _, f := range snap.People[0].Files {
		byName[f.Name] = f
	}

	calls := byName["calls.vcf"]
	if calls.Readiness == nil || !calls.Readiness.QuickCompress || !calls.Readiness.PlainVCF {
		t.Fatalf("expected calls.vcf quick_compress+plain_vcf, got %+v", calls.Readiness)
	}
	if len(calls.Readiness.Repairs) != 1 {
		t.Fatalf("expected 1 repair on calls.vcf, got %+v", calls.Readiness.Repairs)
	}

	ord := byName["ordinary.vcf.gz"]
	if ord.Readiness == nil || !ord.Readiness.QuickCompress || len(ord.Readiness.Repairs) != 1 {
		t.Fatalf("expected ordinary.vcf.gz quick_compress+repair, got %+v", ord.Readiness)
	}

	exist := byName["existing.vcf"]
	if exist.CompressedCopyID != byName["existing.vcf.gz"].ID {
		t.Fatalf("expected existing.vcf compressed_copy_id=%s, got %q", byName["existing.vcf.gz"].ID, exist.CompressedCopyID)
	}
	if exist.Readiness != nil && (exist.Readiness.QuickCompress || exist.Readiness.IndexBlocker != "" || len(exist.Readiness.Repairs) != 0) {
		t.Fatalf("expected existing.vcf quick_compress and index_blocker cleared, got %+v", exist.Readiness)
	}

	diff := byName["different.vcf"]
	if diff.Readiness == nil || !strings.Contains(diff.Readiness.IndexBlocker, "already exists") {
		t.Fatalf("expected different.vcf conflict index_blocker, got %+v", diff.Readiness)
	}

	uns := byName["unsorted.vcf"]
	if uns.Readiness == nil || uns.Readiness.QuickCompress || !uns.Readiness.QuickSort ||
		uns.Readiness.CoordinateSorted == nil || *uns.Readiness.CoordinateSorted {
		t.Fatalf("expected unsorted.vcf quick_sort + coordinate_sorted=false, got %+v", uns.Readiness)
	}

	unsCopy := byName["unsortedcopy.vcf"]
	if unsCopy.CompressedCopyID != "" || unsCopy.Readiness == nil || !unsCopy.Readiness.QuickSort ||
		len(unsCopy.Readiness.Repairs) != 1 {
		t.Fatalf("expected unsortedcopy.vcf vcf/sort repair without compressed_copy_id, got id=%q %+v", unsCopy.CompressedCopyID, unsCopy.Readiness)
	}
	if repair, ok := unsCopy.Readiness.Repairs[0].(RepairTarget); !ok || repair.Op != "vcf/sort" {
		t.Fatalf("expected unsortedcopy.vcf vcf/sort repair without compressed_copy_id, got id=%q %+v", unsCopy.CompressedCopyID, unsCopy.Readiness)
	}

	empty := byName["empty.vcf.gz"]
	if empty.Status != StatusNeedsFix || empty.Readiness == nil || !strings.Contains(empty.Readiness.VariantProblem, "empty (0 bytes)") || len(empty.Readiness.Repairs) != 0 {
		t.Fatalf("unexpected empty.vcf.gz readiness: status=%s readiness=%+v", empty.Status, empty.Readiness)
	}

	frag := byName["fragment.vcf"]
	if frag.Status != StatusNeedsFix || frag.Readiness == nil || !strings.Contains(frag.Readiness.VariantProblem, "##fileformat / #CHROM") || len(frag.Readiness.Repairs) != 0 {
		t.Fatalf("unexpected fragment.vcf readiness: status=%s readiness=%+v", frag.Status, frag.Readiness)
	}
}

func TestVCFReadinessVariantVerdictsCachingPossibleSourcesAndOnlineOnlySafety(t *testing.T) {
	root := realTempDir(t)
	stateDir := realTempDir(t)
	sample := filepath.Join(root, "Bob")
	if err := os.MkdirAll(sample, 0o755); err != nil {
		t.Fatal(err)
	}

	src1Text := "##fileformat=VCFv4.2\n##contig=<ID=5,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tFIXTURE\n5\t1\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
	src2Text := "##fileformat=VCFv4.2\n##contig=<ID=5,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tFIXTURE\n5\t2\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\n"
	combText := "##fileformat=VCFv4.2\n" +
		"##contig=<ID=5,length=1000>\n" +
		"##bcftools_mergeCommand=merge --force-samples -Ov /tmp/part1.vcf.gz /tmp/part2.vcf.gz; Date=Sat Dec 12 2026\n" +
		"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tFIXTURE\t2:FIXTURE\n" +
		"5\t3\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t0/1\n"

	for _, pair := range []struct {
		name string
		text string
	}{
		{"part1.vcf.gz", src1Text},
		{"part2.vcf.gz", src2Text},
	} {
		p := filepath.Join(sample, pair.name)
		if err := os.WriteFile(p, makeBGZFBlock([]byte(pair.text), true), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p+".tbi", []byte("idx"), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	// Combined BGZF VCF WITHOUT 28-byte EOF marker -> variant_check_pending=true.
	combPath := filepath.Join(sample, "combined.vcf.gz")
	if err := os.WriteFile(combPath, makeBGZFBlock([]byte(combText), false), 0o644); err != nil {
		t.Fatal(err)
	}
	// Online-only VCF must never be opened or given readiness!
	cloudPath := filepath.Join(sample, "cloud.vcf")
	if err := os.WriteFile(cloudPath, []byte("not-a-valid-vcf-must-never-be-read"), 0o644); err != nil {
		t.Fatal(err)
	}

	regPath := filepath.Join(stateDir, "library.json")
	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: regPath,
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return filepath.Clean(p) == filepath.Clean(cloudPath), nil
		},
	})

	snap1, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 1: %v", err)
	}
	byName := make(map[string]LibraryFile)
	for _, f := range snap1.People[0].Files {
		byName[f.Name] = f
	}
	comb := byName["combined.vcf.gz"]
	if comb.Status != StatusNeedsFix || comb.Readiness == nil || !comb.Readiness.VariantCheckPending {
		t.Fatalf("expected combined.vcf.gz variant_check_pending=true, got status=%s readiness=%+v", comb.Status, comb.Readiness)
	}
	if len(comb.Readiness.PossibleSources) != 2 || comb.Readiness.PossibleSources[0] != "part1.vcf.gz" || comb.Readiness.PossibleSources[1] != "part2.vcf.gz" {
		t.Fatalf("expected possible_source_names=[part1.vcf.gz part2.vcf.gz], got %+v", comb.Readiness.PossibleSources)
	}
	cloud := byName["cloud.vcf"]
	if cloud.Status != StatusOnlineOnly || cloud.Readiness != nil {
		t.Fatalf("expected cloud.vcf online_only with nil readiness, got status=%s readiness=%+v", cloud.Status, cloud.Readiness)
	}

	// Write a Python-compatible library-variant-facts.json verdict for combined.vcf.gz.
	meta, err := statLocalPathNoFollow(combPath)
	if err != nil {
		t.Fatal(err)
	}
	key := variantVerdictKey(combPath, stampFromMeta(meta))
	verdictsJSON, err := json.Marshal(map[string][]string{
		key: {"variant_truncated", "This file appears cut off: its last record is at 5:3."},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stateDir, "library-variant-facts.json"), verdictsJSON, 0o600); err != nil {
		t.Fatal(err)
	}

	// Next Snapshot automatically sees the updated library-variant-facts.json stamp!
	snap2, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot 2: %v", err)
	}
	var comb2 LibraryFile
	for _, f := range snap2.People[0].Files {
		if f.Name == "combined.vcf.gz" {
			comb2 = f
		}
	}
	if comb2.Readiness == nil || comb2.Readiness.VariantCheckPending || !strings.Contains(comb2.Readiness.VariantProblem, "5:3") {
		t.Fatalf("expected cached verdict clearing variant_check_pending, got %+v", comb2.Readiness)
	}
}

func TestCheckPathsNotLabProtectedEnforcesCatalogAndRegistryLabOriginals(t *testing.T) {
	root := realTempDir(t)
	personDir := filepath.Join(root, "Carol")
	if err := os.MkdirAll(personDir, 0o755); err != nil {
		t.Fatal(err)
	}
	labBAM := filepath.Join(personDir, "lab_original.bam")
	genBAM := filepath.Join(personDir, "derived.bam")
	uncatBAM := filepath.Join(root, "standalone.bam")
	for _, p := range []string{labBAM, genBAM, uncatBAM} {
		if err := os.WriteFile(p, []byte("bam"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	catalog := `schema = "wgsextract.mygenomes.genome/1"
id = "carol-1"
name = "Carol"

[[files]]
path = "lab_original.bam"
role = "alignment"
origin = "lab"

[[files]]
path = "derived.bam"
role = "alignment"
origin = "generated"
`
	if err := os.WriteFile(filepath.Join(personDir, "genome-config.toml"), []byte(catalog), 0o644); err != nil {
		t.Fatal(err)
	}

	svc := NewService(Options{
		AllowedRoots:     []string{root},
		MyGenomesRoot:    root,
		RegistryPath:     filepath.Join(realTempDir(t), "library.json"),
		AllowDestructive: true,
	})

	// 1. Catalogued origin=="lab" MUST be refused with 403 lab_file_protected (#2652).
	err := svc.CheckPathsNotLabProtected(context.Background(), []string{labBAM})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "lab_file_protected" {
		t.Fatalf("expected 403 lab_file_protected for lab original, got %v", err)
	}

	// 2. Catalogued origin=="generated" is allowed.
	if err := svc.CheckPathsNotLabProtected(context.Background(), []string{genBAM}); err != nil {
		t.Fatalf("expected generated BAM allowed, got %v", err)
	}

	// 3. Uncatalogued standalone BAM is allowed.
	if err := svc.CheckPathsNotLabProtected(context.Background(), []string{uncatBAM}); err != nil {
		t.Fatalf("expected uncatalogued BAM allowed, got %v", err)
	}

	// 4. Out-of-scope file is refused with 403 path_not_allowed.
	outside := filepath.Join(realTempDir(t), "outside.bam")
	_ = os.WriteFile(outside, []byte("bam"), 0o644)
	err = svc.CheckPathsNotLabProtected(context.Background(), []string{outside})
	if ae, ok := AsAPIError(err); !ok || ae.Status != 403 || ae.Code != "path_not_allowed" {
		t.Fatalf("expected 403 path_not_allowed for outside file, got %v", err)
	}
}

func TestVariantVerdictsLookupMatches64BitAnd32BitWindowsDevAndBirthTime(t *testing.T) {
	path := filepath.Join(realTempDir(t), "combined.vcf.gz")
	if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	full := FileStamp{
		Dev:         0x123456789abcdef0,
		Ino:         0x0001000000004242,
		Size:        1234,
		MtimeNs:     1700000000000000100,
		CtimeNs:     1700000000000000200,
		BirthTimeNs: 1700000000000000050,
	}
	lowDev := full
	lowDev.Dev = uint64(uint32(full.Dev))

	want := VariantVerdict{Code: "variant_truncated", Message: "last record 5:3"}
	// Verdict written with 64-bit FileIdInfo Dev + BirthTimeNs matches directly.
	snap64 := VariantVerdictsSnapshot{
		Verdicts: map[string]VariantVerdict{
			variantVerdictKeyWithTime(path, full, full.BirthTimeNs): want,
		},
	}
	if got, ok := snap64.Lookup(path, full); !ok || got != want {
		t.Fatalf("64-bit Dev + BirthTimeNs lookup failed: got=%+v ok=%v", got, ok)
	}
	// Verdict written with 32-bit ByHandleFileInformation Dev + BirthTimeNs also matches.
	snap32 := VariantVerdictsSnapshot{
		Verdicts: map[string]VariantVerdict{
			variantVerdictKeyWithTime(path, lowDev, full.BirthTimeNs): want,
		},
	}
	if got, ok := snap32.Lookup(path, full); !ok || got != want {
		t.Fatalf("32-bit Dev fallback lookup failed: got=%+v ok=%v", got, ok)
	}
}

func TestVariantVerdictsRequireFullReFSVolumeSerial(t *testing.T) {
	dir := realTempDir(t)
	path := filepath.Join(dir, "combined.vcf.gz")
	stamp := FileStamp{
		Dev: 0x123456789abcdef0, Ino: 42, Ino128: "21510803604584929268072516",
		Size: 1234, MtimeNs: 100, CtimeNs: 200, BirthTimeNs: 300,
	}
	// The file ID is unique only within its volume. Another volume can use
	// the same ID and have a serial equal to the low half of this one.
	other := stamp
	other.Dev = 0x9abcdef0
	cache := filepath.Join(dir, "library-variant-facts.json")
	raw, err := json.Marshal(map[string][]string{
		variantVerdictKeyWithTime(path, other, other.BirthTimeNs): {"variant_truncated", "saved on another volume"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cache, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	saved := readVariantVerdictsFile(t.Context(), cache, nil)
	if got, ok := saved.Lookup(path, other); !ok || got.Code != "variant_truncated" {
		t.Fatalf("expected saved verdict for the original volume, got %+v, ok=%v", got, ok)
	}
	if got, ok := saved.Lookup(path, stamp); ok {
		t.Fatalf("ReFS verdict matched only the low 32 bits of the volume serial: %+v", got)
	}
}

// #2888: a plain VCF whose copy names are taken must never be offered a fix whose preflight refuses.
func TestVCFReadinessCopyNameConflictsOfferOnlyWorkingFixes(t *testing.T) {
	root := realTempDir(t)
	sample := filepath.Join(root, "Alice")
	if err := os.MkdirAll(sample, 0o755); err != nil {
		t.Fatal(err)
	}
	simpleVCF := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n"
	otherVCF := strings.ReplaceAll(simpleVCF, "A\tG", "A\tT")
	write := func(name string, data []byte) string {
		p := filepath.Join(sample, name)
		if err := os.WriteFile(p, data, 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	// Unrelated compressed copy; the sorted copy name is free -> a sorted copy is the working fix.
	sortable := write("sortable.vcf", []byte(simpleVCF))
	write("sortable.vcf.gz", makeBGZFBlock([]byte(otherVCF), true))
	// Both copy names taken by unrelated files -> an explanation and no fix.
	write("taken.vcf", []byte(simpleVCF))
	write("taken.vcf.gz", makeBGZFBlock([]byte(otherVCF), true))
	write("taken_sorted.vcf.gz", makeBGZFBlock([]byte(otherVCF), true))
	// Only orphan indexes hold both copy names -> the same explanation, which names indexes too.
	write("orphan.vcf", []byte(simpleVCF))
	write("orphan.vcf.gz.tbi", []byte("idx"))
	write("orphan_sorted.vcf.gz.csi", []byte("idx"))
	// A matching, indexed sorted sibling without a recorded sort is not a confirmed copy.
	write("matching.vcf", []byte(simpleVCF))
	write("matching.vcf.gz", makeBGZFBlock([]byte(otherVCF), true))
	write("matching_sorted.vcf.gz", makeBGZFBlock([]byte(simpleVCF), true))
	write("matching_sorted.vcf.gz.tbi", []byte("idx"))

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(realTempDir(t), "library.json"),
	})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	byName := make(map[string]LibraryFile)
	for _, person := range snap.People {
		for _, f := range person.Files {
			byName[f.Name] = f
		}
	}

	got := byName["sortable.vcf"]
	if got.Readiness == nil || !strings.Contains(got.Readiness.IndexBlocker, "compressed file with this name already exists") {
		t.Fatalf("expected sortable.vcf compressed-copy conflict, got %+v", got.Readiness)
	}
	want := makeRepairHint("vcf/sort", sortable, map[string]any{"input": sortable, "new_copy": true})
	if len(got.Readiness.Repairs) != 1 || !jsonEqual(t, got.Readiness.Repairs[0], want) {
		t.Fatalf("expected sortable.vcf vcf/sort new_copy repair, got %+v", got.Readiness.Repairs)
	}

	for _, name := range []string{"taken.vcf", "orphan.vcf", "matching.vcf"} {
		got = byName[name]
		if got.Readiness == nil || got.Readiness.IndexBlocker != vcfCopyNamesTakenMessage || len(got.Readiness.Repairs) != 0 || got.CompressedCopyID != "" {
			t.Fatalf("expected %s names-taken guidance without repairs, got id=%q %+v", name, got.CompressedCopyID, got.Readiness)
		}
	}
}

// #2888: a read-only folder never gets a sorted-copy fix, because vcf/sort's preflight refuses it.
func TestVCFReadinessCopyNameConflictInReadOnlyFolderOffersNoFix(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("needs a POSIX folder this user can't write")
	}
	root := realTempDir(t)
	sample := filepath.Join(root, "Alice")
	if err := os.MkdirAll(sample, 0o755); err != nil {
		t.Fatal(err)
	}
	simpleVCF := "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t2\t.\tA\tG\t.\tPASS\t.\n"
	if err := os.WriteFile(filepath.Join(sample, "locked.vcf"), []byte(simpleVCF), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sample, "locked.vcf.gz"), makeBGZFBlock([]byte(strings.ReplaceAll(simpleVCF, "A\tG", "A\tT")), true), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(sample, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(sample, 0o755) })

	svc := NewService(Options{
		AllowedRoots: []string{root},
		RegistryPath: filepath.Join(realTempDir(t), "library.json"),
	})
	snap, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	for _, f := range snap.People[0].Files {
		if f.Name != "locked.vcf" {
			continue
		}
		if f.Readiness == nil || f.Readiness.IndexBlocker != folderNotWritableMessage || len(f.Readiness.Repairs) != 0 {
			t.Fatalf("expected locked.vcf folder-not-writable guidance without repairs, got %+v", f.Readiness)
		}
		return
	}
	t.Fatal("locked.vcf missing from the snapshot")
}

func jsonEqual(t *testing.T, a, b any) bool {
	t.Helper()
	ja, err := json.Marshal(a)
	if err != nil {
		t.Fatal(err)
	}
	jb, err := json.Marshal(b)
	if err != nil {
		t.Fatal(err)
	}
	return bytes.Equal(ja, jb)
}
