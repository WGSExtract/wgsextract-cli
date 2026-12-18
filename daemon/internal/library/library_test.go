package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"hash/crc32"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func buildTestBGZF(tb testing.TB, payload []byte) []byte {
	tb.Helper()
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	gz.Header.Extra = []byte{'B', 'C', 2, 0, 0, 0}
	if _, err := gz.Write(payload); err != nil {
		tb.Fatalf("gzip write: %v", err)
	}
	if err := gz.Close(); err != nil {
		tb.Fatalf("gzip close: %v", err)
	}
	block := buf.Bytes()
	binary.LittleEndian.PutUint16(block[16:18], uint16(len(block)-1))
	eofBlock := []byte{
		0x1f, 0x8b, 0x08, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff,
		0x06, 0x00, 0x42, 0x43, 0x02, 0x00, 0x1b, 0x00, 0x03, 0x00,
		0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	}
	return append(block, eofBlock...)
}

func buildTestBAM(tb testing.TB, samText string) []byte {
	tb.Helper()
	var raw bytes.Buffer
	raw.WriteString("BAM\x01")
	_ = binary.Write(&raw, binary.LittleEndian, int32(len(samText)))
	raw.WriteString(samText)
	_ = binary.Write(&raw, binary.LittleEndian, int32(0)) // n_ref=0 when @SQ in text
	return buildTestBGZF(tb, raw.Bytes())
}

// buildTestCRAM3 constructs a minimal valid CRAM 3.0 file with container 0 holding samText.
func buildTestCRAM3(tb testing.TB, samText string) []byte {
	tb.Helper()
	var out bytes.Buffer
	// 26-byte CRAM 3.0 file definition.
	var def [26]byte
	copy(def[:4], "CRAM")
	def[4] = 3
	def[5] = 0
	out.Write(def[:])

	// Block payload: 4-byte LE text length + SAM header text.
	var blockData bytes.Buffer
	_ = binary.Write(&blockData, binary.LittleEndian, uint32(len(samText)))
	blockData.WriteString(samText)
	rawBytes := blockData.Bytes()

	// Uncompressed block (method=0, contentType=0, contentID=0).
	var block bytes.Buffer
	block.WriteByte(0) // method=raw
	block.WriteByte(0) // contentType=FILE_HEADER
	block.WriteByte(0) // contentID=0 (ITF8)
	writeTestITF8(&block, int32(len(rawBytes)))
	writeTestITF8(&block, int32(len(rawBytes)))
	block.Write(rawBytes)
	blockCRC := crc32.ChecksumIEEE(block.Bytes())
	_ = binary.Write(&block, binary.LittleEndian, blockCRC)

	// Container 0 header (before CRC).
	var chdr bytes.Buffer
	_ = binary.Write(&chdr, binary.LittleEndian, int32(block.Len()))
	chdr.WriteByte(0) // refID=0
	chdr.WriteByte(0) // alignStart=0
	chdr.WriteByte(0) // alignSpan=0
	chdr.WriteByte(0) // numRecords=0
	chdr.WriteByte(0) // recordCounter=0 (LTF8)
	chdr.WriteByte(0) // bases=0 (LTF8)
	chdr.WriteByte(1) // numBlocks=1
	chdr.WriteByte(0) // numLandmarks=0
	hdrCRC := crc32.ChecksumIEEE(chdr.Bytes())
	_ = binary.Write(&chdr, binary.LittleEndian, hdrCRC)

	out.Write(chdr.Bytes())
	out.Write(block.Bytes())
	return out.Bytes()
}

func writeTestITF8(w *bytes.Buffer, v int32) {
	u := uint32(v)
	switch {
	case u < 0x80:
		w.WriteByte(byte(u))
	case u < 0x4000:
		w.WriteByte(byte(0x80 | (u >> 8)))
		w.WriteByte(byte(u & 0xFF))
	default:
		w.WriteByte(byte(0xC0 | (u >> 16)))
		w.WriteByte(byte((u >> 8) & 0xFF))
		w.WriteByte(byte(u & 0xFF))
	}
}

func writeFile(tb testing.TB, path string, data []byte) {
	tb.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		tb.Fatalf("mkdir %s: %v", filepath.Dir(path), err)
	}
	if err := os.WriteFile(path, data, 0o644); err != nil {
		tb.Fatalf("write %s: %v", path, err)
	}
}

func findPersonByName(t *testing.T, lib *Library, name string) LibraryPerson {
	t.Helper()
	for _, p := range lib.People {
		if p.Name == name {
			return p
		}
	}
	t.Fatalf("person %q not found in %+v", name, lib.People)
	return LibraryPerson{}
}

func findFileByName(t *testing.T, files []LibraryFile, name string) LibraryFile {
	t.Helper()
	for _, f := range files {
		if f.Name == name {
			return f
		}
	}
	t.Fatalf("file %q not found in %+v", name, files)
	return LibraryFile{}
}

func realTempDir(tb testing.TB) string {
	tb.Helper()
	d := tb.TempDir()
	if real, err := filepath.EvalSymlinks(d); err == nil {
		return real
	}
	return d
}

func TestScanClassificationHTSAndCompanions(t *testing.T) {
	root := realTempDir(t)
	personDir := filepath.Join(root, "ken-mcdonald")
	cramDir := filepath.Join(personDir, "cram")
	vcfDir := filepath.Join(personDir, "vcf")

	// 1. BAM (hg38, coordinate-sorted) + fresh .bai
	bamPath := filepath.Join(personDir, "sample.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@RG\tID:1\tSM:KEN\n"))
	baiPath := bamPath + ".bai"
	writeFile(t, baiPath, []byte("BAI\x01"))
	future := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(baiPath, future, future)

	// 2. CRAM 3.0 (hg19, coordinate-sorted) + stale .crai
	cramPath := filepath.Join(cramDir, "sample.cram")
	writeFile(t, cramPath, buildTestCRAM3(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"))
	craiPath := cramPath + ".crai"
	writeFile(t, craiPath, []byte("crai"))
	past := time.Now().Add(-10 * time.Second)
	_ = os.Chtimes(craiPath, past, past)

	// 3. BGZF VCF (hg38, DeepVariant 1.6.1) + fresh .tbi + plain .vcf sibling
	vcfText := "##fileformat=VCFv4.2\n##DeepVariant_version=\"1.6.1\"\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tKEN\n"
	vcfGzPath := filepath.Join(vcfDir, "calls.vcf.gz")
	writeFile(t, vcfGzPath, buildTestBGZF(t, []byte(vcfText)))
	tbiPath := vcfGzPath + ".tbi"
	writeFile(t, tbiPath, []byte("TBI\x01"))
	_ = os.Chtimes(tbiPath, future, future)
	plainVCFPath := filepath.Join(vcfDir, "calls.vcf")
	writeFile(t, plainVCFPath, []byte(vcfText))

	// 4. dFASTA (t2t) + .fai
	dfnaPath := filepath.Join(personDir, "diploid.dfna")
	writeFile(t, dfnaPath, []byte(">chr1 [LN=248387328] [reference=T2Tv20] [caller=deepvariant]\nACGTACGT\n"))
	faiPath := dfnaPath + ".fai"
	writeFile(t, faiPath, []byte("chr1\t8\t60\t8\t9\n"))
	_ = os.Chtimes(faiPath, future, future)

	// 5. Microarray 23andMe .txt (build 37, v5)
	rawPath := filepath.Join(personDir, "23andme_export.txt")
	writeFile(t, rawPath, []byte("# This data file generated by 23andMe at: Mon Jan 01 2024\n# build 37\n# array version: v5\n# rsid\tchromosome\tposition\tgenotype\nrs12345\t1\t1000\tAA\n"))

	// 6. Header-only microarray template inside head/ (MUST be skipped)
	writeFile(t, filepath.Join(personDir, "head", "23andme_v5.txt"), []byte("# 23andMe\n# rsid\tchromosome\tposition\tgenotype\n"))

	// 7. Paired FASTQ (.gz) + uncompressed FASTQ (needs_fix)
	var fqBuf bytes.Buffer
	gz := gzip.NewWriter(&fqBuf)
	_, _ = gz.Write([]byte("@read1\nACGT\n+\nIIII\n"))
	_ = gz.Close()
	writeFile(t, filepath.Join(personDir, "reads_R1.fastq.gz"), fqBuf.Bytes())
	writeFile(t, filepath.Join(personDir, "reads_R2.fastq.gz"), fqBuf.Bytes())
	writeFile(t, filepath.Join(personDir, "raw_reads.fastq"), []byte("@read1\nACGT\n+\nIIII\n"))

	// 8. Non-genomic .txt, hidden .wgse-quarantine, and reference library folder (all MUST be skipped)
	writeFile(t, filepath.Join(personDir, "notes.txt"), []byte("just a plain readme note"))
	writeFile(t, filepath.Join(root, ".wgse-quarantine", "hidden.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
	writeFile(t, filepath.Join(root, "reflib", "genomes", "hs38.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
	writeFile(t, filepath.Join(root, "reflib", "downloads", "keep.txt"), []byte("ref"))

	// Verify dataless.WithoutMaterialization wraps header reads.
	var policyOffCalls atomic.Int64
	restore := dataless.SetThreadPolicyHookForTest(func(policy int32, fn func() error) error {
		if policy == dataless.IOPolMaterializeDatalessFilesOff {
			policyOffCalls.Add(1)
		}
		return fn()
	})
	defer restore()

	svc := NewService(Options{AllowedRoots: []string{root}})
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	if policyOffCalls.Load() == 0 {
		t.Fatal("expected dataless.WithoutMaterialization to wrap header reads")
	}

	if len(lib.People) != 1 {
		t.Fatalf("expected 1 person (Ken McDonald), got %d: %+v", len(lib.People), lib.People)
	}
	ken := findPersonByName(t, lib, "Ken McDonald")
	if len(ken.Files) != 9 {
		t.Fatalf("expected 9 files for Ken McDonald (header template, notes, hidden, reflib skipped), got %d: %+v", len(ken.Files), ken.Files)
	}

	bam := findFileByName(t, ken.Files, "sample.bam")
	if bam.Kind != KindBAM || bam.Build != "hg38" || bam.RefSignature == "" || bam.Status != StatusReady {
		t.Fatalf("unexpected BAM: %+v", bam)
	}
	if bam.Readiness == nil || bam.Readiness.Index != "present" || bam.Readiness.CoordinateSorted == nil || !*bam.Readiness.CoordinateSorted {
		t.Fatalf("unexpected BAM readiness: %+v", bam.Readiness)
	}

	cram := findFileByName(t, ken.Files, "sample.cram")
	if cram.Kind != KindCRAM || cram.Build != "hg19" || cram.Folder != "cram" {
		t.Fatalf("unexpected CRAM: %+v", cram)
	}
	if cram.Readiness == nil || cram.Readiness.Index != "stale" {
		t.Fatalf("expected stale CRAM index, got %+v", cram.Readiness)
	}

	vcfGz := findFileByName(t, ken.Files, "calls.vcf.gz")
	if vcfGz.Kind != KindVCF || vcfGz.Build != "hg38" || vcfGz.Caller != "DeepVariant 1.6.1" || vcfGz.Folder != "vcf" {
		t.Fatalf("unexpected VCF.gz: %+v", vcfGz)
	}
	if vcfGz.Readiness == nil || vcfGz.Readiness.Index != "present" {
		t.Fatalf("expected present VCF index, got %+v", vcfGz.Readiness)
	}

	plainVCF := findFileByName(t, ken.Files, "calls.vcf")
	if plainVCF.CompressedCopyID != vcfGz.ID {
		t.Fatalf("expected plain VCF compressed_copy_id=%s, got %q", vcfGz.ID, plainVCF.CompressedCopyID)
	}

	dfna := findFileByName(t, ken.Files, "diploid.dfna")
	if dfna.Kind != KindDFASTA || dfna.Build != "t2t" || dfna.Ref != "T2Tv20" || dfna.Caller != "DeepVariant" {
		t.Fatalf("unexpected dFASTA: %+v", dfna)
	}
	if dfna.Readiness == nil || dfna.Readiness.Index != "present" {
		t.Fatalf("unexpected dFASTA readiness: %+v", dfna.Readiness)
	}

	raw := findFileByName(t, ken.Files, "23andme_export.txt")
	if raw.Kind != KindRAW || raw.Build != "GRCh37" || raw.Kit != "23andMe v5" {
		t.Fatalf("unexpected RAW microarray: %+v", raw)
	}

	r1 := findFileByName(t, ken.Files, "reads_R1.fastq.gz")
	r2 := findFileByName(t, ken.Files, "reads_R2.fastq.gz")
	if len(r1.CompanionIDs) != 1 || r1.CompanionIDs[0] != r2.ID {
		t.Fatalf("expected R1 companion=%s, got %+v", r2.ID, r1.CompanionIDs)
	}

	uncompFQ := findFileByName(t, ken.Files, "raw_reads.fastq")
	if uncompFQ.Status != StatusNeedsFix || uncompFQ.Readiness == nil || !uncompFQ.Readiness.FastqUncompressed {
		t.Fatalf("expected uncompressed FASTQ needs_fix, got %+v", uncompFQ)
	}
}

func TestMyGenomesConfigSampleWorkspaceAndInvalidUTF8(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "alice_folder")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	hiddenVCF := filepath.Join(aliceDir, "hidden_work.vcf.gz")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, hiddenVCF, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))

	// Compute real wgse-fp1 fingerprint for alice.bam so wgsextract.sample.toml matches.
	canonAlice, err := confined.CanonicalRoot(aliceDir)
	if err != nil {
		t.Fatalf("CanonicalRoot: %v", err)
	}
	dirFD, err := confined.OpenDirNoFollow(canonAlice)
	if err != nil {
		t.Fatalf("OpenDirNoFollow: %v", err)
	}
	fp, err := ComputeFingerprint(dirFD, "alice.bam")
	_ = dirFD.Close()
	if err != nil || !strings.HasPrefix(fp, "wgse-fp1:") {
		t.Fatalf("ComputeFingerprint: fp=%q err=%v", fp, err)
	}

	genomeCfg := `
alignment = "alice.bam"

[entry]
name = "Alice Example"
note = "WGS 30x"
relationship = "Mother"
first_tested = "2024-03"

[[files]]
path = "alice.bam"
role = "alignment"
origin = "lab"

[[files]]
path = "hidden_work.vcf.gz"
role = "vcf"
origin = "generated"
hidden = true
`
	writeFile(t, filepath.Join(aliceDir, GenomeConfigFileName), []byte(genomeCfg))

	sampleTOML := fmt.Sprintf(`
schema = "wgsextract.sample/1"

[override]
sex = "f"

[detected."alice.bam"]
fingerprint = %q

[detected."alice.bam".build]
value = "hg38"
version = 4

[detected."alice.bam".mean_coverage]
value = 32.4
method = "sampled_windows"
version = 2

[detected."alice.bam".sex]
value = "Female"
method = "chrX/chrY ratio"
confidence = "high"
version = 8
`, fp)
	writeFile(t, filepath.Join(aliceDir, WorkspaceFileName), []byte(sampleTOML))

	// Person with invalid UTF-8 in genome-config.toml and wgsextract.sample.toml (#2665).
	bobDir := filepath.Join(root, "bob")
	writeFile(t, filepath.Join(bobDir, "bob.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(bobDir, GenomeConfigFileName), []byte("[entry]\nname = \"Bad\xff\xfeUTF8\"\n"))
	writeFile(t, filepath.Join(bobDir, WorkspaceFileName), []byte("schema = \"wgsextract.sample/1\"\n\xff\xfe"))

	// Removed person -> files move to unassigned.
	removedDir := filepath.Join(root, "removed_person")
	writeFile(t, filepath.Join(removedDir, "orphan.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(removedDir, GenomeConfigFileName), []byte("[entry]\nname = \"Gone\"\nremoved = true\n"))

	svc := NewService(Options{
		AllowedRoots:  []string{root},
		MyGenomesRoot: root,
	})

	// Desktop include_unlisted=true
	full, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot full: %v", err)
	}
	alice := findPersonByName(t, full, "Alice Example")
	if alice.Note != "WGS 30x" || alice.Relationship != "Mother" || alice.FirstTested != "2024-03" {
		t.Fatalf("unexpected Alice metadata: %+v", alice)
	}
	if alice.SexEvidence == nil || alice.SexEvidence.Value != "Female" || !alice.SexEvidence.Declared {
		t.Fatalf("expected declared Female sex_evidence on Alice, got %+v", alice.SexEvidence)
	}
	if len(alice.Files) != 1 {
		t.Fatalf("expected 1 visible file for Alice (hidden file unlisted), got %d", len(alice.Files))
	}
	abam := alice.Files[0]
	if !abam.Primary || abam.Origin != OriginLab || abam.Build != "hg38" {
		t.Fatalf("unexpected Alice BAM: %+v", abam)
	}
	if abam.Depth == nil || *abam.Depth != 32.4 || !abam.DepthEstimated {
		t.Fatalf("expected depth=32.4 estimated=true, got depth=%v est=%v", abam.Depth, abam.DepthEstimated)
	}
	if abam.ObservedSex == nil || abam.ObservedSex.Value != "Female" || abam.ObservedSex.Declared {
		t.Fatalf("expected observed_sex Female declared=false, got %+v", abam.ObservedSex)
	}
	if len(full.Unlisted) != 1 || full.Unlisted[0].Name != "hidden_work.vcf.gz" || full.Unlisted[0].Origin != OriginGenerated {
		t.Fatalf("expected hidden_work.vcf.gz in unlisted, got %+v", full.Unlisted)
	}

	bob := findPersonByName(t, full, "bob")
	if !bob.CatalogUnreadable {
		t.Fatalf("expected bob.catalog_unreadable=true for invalid UTF-8 genome-config.toml, got %+v", bob)
	}

	if len(full.Unassigned) != 1 || full.Unassigned[0].Name != "orphan.bam" {
		t.Fatalf("expected removed person's orphan.bam in unassigned, got %+v", full.Unassigned)
	}

	// Remote redaction MUST strip ALL raw host filesystem paths, locations, folders, unlisted.
	remote, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true, RedactRemote: true})
	if err != nil {
		t.Fatalf("Snapshot remote: %v", err)
	}
	rawJSON, err := json.Marshal(remote)
	if err != nil {
		t.Fatalf("marshal remote: %v", err)
	}
	body := string(rawJSON)
	canonRoot, _ := confined.CanonicalRoot(root)
	for _, forbidden := range []string{root, canonRoot, aliceDir, bamPath, `"location":`, `"folder":`, "hidden_work.vcf.gz"} {
		if strings.Contains(body, forbidden) {
			t.Fatalf("remote JSON leaked forbidden path/field %q:\n%s", forbidden, body)
		}
	}
	if len(remote.Unlisted) != 0 {
		t.Fatalf("expected empty unlisted in remote snapshot, got %d", len(remote.Unlisted))
	}
}

func TestOnlineOnlyPlaceholderNeverOpened(t *testing.T) {
	root := realTempDir(t)
	personDir := filepath.Join(root, "cloud_user")
	bamPath := filepath.Join(personDir, "cloud.bam")
	txtPath := filepath.Join(personDir, "maybe_raw.txt")
	localBAM := filepath.Join(personDir, "local.bam")

	// Intentionally write invalid/garbage bytes into cloud placeholders so if they were
	// opened or sniffed it would show up; also test with custom IsOnlineOnlyPath hook.
	writeFile(t, bamPath, []byte("not-a-bam-must-never-be-read"))
	writeFile(t, txtPath, []byte("23andMe header must never be read"))
	writeFile(t, localBAM, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	canonCloudBAM, _ := filepath.EvalSymlinks(bamPath)
	canonCloudTXT, _ := filepath.EvalSymlinks(txtPath)
	cloudSet := map[string]bool{
		bamPath:       true,
		txtPath:       true,
		canonCloudBAM: true,
		canonCloudTXT: true,
	}

	svc := NewService(Options{
		AllowedRoots: []string{root},
		IsOnlineOnlyPath: func(_ context.Context, p string) (bool, error) {
			return cloudSet[p], nil
		},
	})

	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	person := findPersonByName(t, lib, "Cloud User")

	cbam := findFileByName(t, person.Files, "cloud.bam")
	if cbam.Kind != KindBAM || cbam.Status != StatusOnlineOnly || !cbam.OnlineOnly {
		t.Fatalf("expected cloud.bam indexed from stat with status=online_only, online_only=true; got %+v", cbam)
	}
	if cbam.SizeBytes != int64(len("not-a-bam-must-never-be-read")) {
		t.Fatalf("expected stat size preserved, got %d", cbam.SizeBytes)
	}

	ctxt := findFileByName(t, person.Files, "maybe_raw.txt")
	if ctxt.Kind != KindUnknown || ctxt.Status != StatusOnlineOnly || !ctxt.OnlineOnly {
		t.Fatalf("expected maybe_raw.txt indexed as unknown + online_only without reading; got %+v", ctxt)
	}

	lbam := findFileByName(t, person.Files, "local.bam")
	if lbam.Kind != KindBAM || lbam.Status != StatusReady || lbam.OnlineOnly || lbam.Build != "hg38" {
		t.Fatalf("expected local.bam ready + hg38, got %+v", lbam)
	}
}

func TestCacheHitAndMtimeInvalidation(t *testing.T) {
	root := realTempDir(t)
	p1 := filepath.Join(root, "person_a")
	p2 := filepath.Join(root, "person_b")
	bam1 := filepath.Join(p1, "a.bam")
	bam2 := filepath.Join(p2, "b.bam")
	writeFile(t, bam1, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, bam2, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"))

	svc := NewService(Options{AllowedRoots: []string{root}})
	useSettledObservationClock(svc)

	// 1. Cold scan.
	s1, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("cold Snapshot: %v", err)
	}
	st1 := svc.Stats()
	if st1.SnapshotMisses != 1 || st1.SnapshotHits != 0 || st1.HeaderCacheMisses != 2 {
		t.Fatalf("unexpected cold stats: %+v", st1)
	}

	// 2. Warm scan on unchanged tree -> full snapshot cache hit, zero new dir or header reads.
	s2, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("warm Snapshot: %v", err)
	}
	if s2.Version != s1.Version {
		t.Fatalf("expected identical version on unchanged tree: %s vs %s", s1.Version, s2.Version)
	}
	st2 := svc.Stats()
	if st2.SnapshotHits != 1 || st2.DirCacheMisses != st1.DirCacheMisses || st2.HeaderCacheMisses != st1.HeaderCacheMisses {
		t.Fatalf("expected zero rescan/header reads on warm hit: before=%+v after=%+v", st1, st2)
	}

	// 3. Add a new file to person_a -> only person_a rescanned; person_b hits dir cache; a.bam hits header cache.
	vcfNew := filepath.Join(p1, "added.vcf.gz")
	writeFile(t, vcfNew, buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
	future := time.Now().Add(3 * time.Second)
	_ = os.Chtimes(p1, future, future)

	s3, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("after add Snapshot: %v", err)
	}
	if s3.Version == s2.Version {
		t.Fatal("expected new version after adding file")
	}
	pa := findPersonByName(t, s3, "Person A")
	if len(pa.Files) != 2 {
		t.Fatalf("expected 2 files for Person A after add, got %d", len(pa.Files))
	}
	st3 := svc.Stats()
	if st3.DirCacheHits == 0 {
		t.Fatalf("expected unchanged directories to hit dir cache, got %+v", st3)
	}
	if st3.HeaderCacheMisses != st2.HeaderCacheMisses+1 {
		t.Fatalf("expected only 1 new header read (added.vcf.gz), got before=%d after=%d", st2.HeaderCacheMisses, st3.HeaderCacheMisses)
	}

	// 4. Modify existing file in-place (changing its build from hg19 -> t2t without renaming).
	writeFile(t, bam2, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248387328\n"))
	later := time.Now().Add(5 * time.Second)
	_ = os.Chtimes(bam2, later, later)

	s4, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("after in-place edit Snapshot: %v", err)
	}
	if s4.Version == s3.Version {
		t.Fatal("expected version change after in-place file modification")
	}
	pb := findPersonByName(t, s4, "Person B")
	if pb.Files[0].Build != "t2t" {
		t.Fatalf("expected updated build=t2t after in-place BAM rewrite, got %q", pb.Files[0].Build)
	}

	// 5. JobEpoch bump forces immediate cache invalidation.
	st4 := svc.Stats()
	s5, err := svc.Snapshot(context.Background(), SnapshotOptions{JobEpoch: 1})
	if err != nil {
		t.Fatalf("after JobEpoch Snapshot: %v", err)
	}
	st5 := svc.Stats()
	if st5.SnapshotMisses != st4.SnapshotMisses+1 || st5.SnapshotHits != st4.SnapshotHits || s5.Version != s4.Version {
		t.Fatalf("expected JobEpoch bump to force snapshot miss: before=%+v after=%+v", st4, st5)
	}
}

func TestBoundedDepthAndFileLimits(t *testing.T) {
	t.Run("MaxDepth", func(t *testing.T) {
		root := realTempDir(t)
		deep := filepath.Join(root, "p1", "d1", "d2", "d3")
		writeFile(t, filepath.Join(deep, "too_deep.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))
		writeFile(t, filepath.Join(root, "p1", "shallow.bam"), buildTestBAM(t, "@HD\tVN:1.6\n"))

		svc := NewService(Options{
			AllowedRoots: []string{root},
			MaxDepth:     2,
		})
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		if !lib.Truncated {
			t.Fatal("expected Truncated=true when MaxDepth exceeded")
		}
		p := findPersonByName(t, lib, "P1")
		if len(p.Files) != 1 || p.Files[0].Name != "shallow.bam" {
			t.Fatalf("expected only shallow.bam within MaxDepth=2, got %+v", p.Files)
		}
	})

	t.Run("MaxFiles_ColdInspectionBounded", func(t *testing.T) {
		root := realTempDir(t)
		pdir := filepath.Join(root, "alice")
		bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
		for i := 0; i < 10; i++ {
			writeFile(t, filepath.Join(pdir, fmt.Sprintf("f_%02d.bam", i)), bam)
		}

		svc := NewService(Options{
			AllowedRoots: []string{root},
			MaxFiles:     3,
		})
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		if !lib.Truncated {
			t.Fatal("expected Truncated=true when MaxFiles exceeded")
		}
		total := len(lib.Unassigned)
		for _, p := range lib.People {
			total += len(p.Files)
		}
		if total != 3 {
			t.Fatalf("expected exactly 3 files within MaxFiles=3, got %d", total)
		}
		st := svc.Stats()
		if st.HeaderCacheMisses > 3 {
			t.Fatalf("expected cold header inspections bounded by MaxFiles=3, got %d", st.HeaderCacheMisses)
		}
	})

	t.Run("MaxFiles_WarmPartialRebuildEnforcesRemainingBudget", func(t *testing.T) {
		root := realTempDir(t)
		dirA := filepath.Join(root, "a_person")
		dirB := filepath.Join(root, "b_person")
		bam := buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n")
		writeFile(t, filepath.Join(dirA, "a1.bam"), bam)
		for i := 0; i < 4; i++ {
			writeFile(t, filepath.Join(dirB, fmt.Sprintf("b%d.bam", i)), bam)
		}

		svc := NewService(Options{
			AllowedRoots: []string{root},
			MaxFiles:     5,
		})
		s1, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("initial Snapshot: %v", err)
		}
		if s1.Truncated {
			t.Fatal("expected initial 5-file scan not truncated")
		}

		// Grow earlier dirA by 2 files -> partial rebuild reuses cached dirB but MUST NOT exceed MaxFiles=5!
		writeFile(t, filepath.Join(dirA, "a2.bam"), bam)
		writeFile(t, filepath.Join(dirA, "a3.bam"), bam)
		future := time.Now().Add(3 * time.Second)
		_ = os.Chtimes(dirA, future, future)

		s2, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("post-growth Snapshot: %v", err)
		}
		if !s2.Truncated {
			t.Fatal("expected Truncated=true after dirA grew past MaxFiles=5")
		}
		total := len(s2.Unassigned)
		for _, p := range s2.People {
			total += len(p.Files)
		}
		if total > 5 {
			t.Fatalf("warm partial rebuild exceeded MaxFiles=5: got %d files", total)
		}
	})

	t.Run("MaxEntries_Bounded", func(t *testing.T) {
		root := realTempDir(t)
		pdir := filepath.Join(root, "bob")
		bam := buildTestBAM(t, "@HD\tVN:1.6\n")
		for i := 0; i < 20; i++ {
			writeFile(t, filepath.Join(pdir, fmt.Sprintf("e_%02d.bam", i)), bam)
		}
		svc := NewService(Options{
			AllowedRoots: []string{root},
			MaxEntries:   5,
		})
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			t.Fatalf("Snapshot: %v", err)
		}
		if !lib.Truncated {
			t.Fatal("expected Truncated=true when MaxEntries exceeded")
		}
		total := len(lib.Unassigned)
		for _, p := range lib.People {
			total += len(p.Files)
		}
		if total > 5 {
			t.Fatalf("expected <= 5 files when MaxEntries=5, got %d", total)
		}
	})
}

func BenchmarkLibraryScan(b *testing.B) {
	root := realTempDir(b)
	bamData := buildTestBAM(b, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@RG\tID:1\tSM:BENCH\n")
	vcfData := buildTestBGZF(b, []byte("##fileformat=VCFv4.2\n##DeepVariant_version=\"1.6.1\"\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))

	// Create 1,000 genomic files distributed across 20 person directories (50 files per person).
	const numPeople = 20
	const filesPerPerson = 50
	for p := 0; p < numPeople; p++ {
		pdir := filepath.Join(root, fmt.Sprintf("tester_%02d", p))
		writeFile(b, filepath.Join(pdir, GenomeConfigFileName), []byte(fmt.Sprintf("[entry]\nname = \"Tester %02d\"\n", p)))
		for f := 0; f < filesPerPerson; f++ {
			if f%2 == 0 {
				writeFile(b, filepath.Join(pdir, fmt.Sprintf("sample_%03d.bam", f)), bamData)
			} else {
				writeFile(b, filepath.Join(pdir, fmt.Sprintf("sample_%03d.vcf.gz", f)), vcfData)
			}
		}
	}

	b.Run("Cold_1000Files", func(b *testing.B) {
		b.ReportAllocs()
		b.ResetTimer()
		for i := 0; i < b.N; i++ {
			svc := NewService(Options{AllowedRoots: []string{root}})
			lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				b.Fatalf("cold Snapshot: %v", err)
			}
			if len(lib.People) != numPeople {
				b.Fatalf("expected %d people, got %d", numPeople, len(lib.People))
			}
		}
	})

	b.Run("Warm_1000Files", func(b *testing.B) {
		svc := NewService(Options{AllowedRoots: []string{root}})
		// Prime cache once.
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
		if err != nil {
			b.Fatalf("prime Snapshot: %v", err)
		}
		if len(lib.People) != numPeople {
			b.Fatalf("expected %d people, got %d", numPeople, len(lib.People))
		}
		b.ReportAllocs()
		b.ResetTimer()
		for i := 0; i < b.N; i++ {
			got, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				b.Fatalf("warm Snapshot: %v", err)
			}
			if got.Version != lib.Version {
				b.Fatalf("unexpected version drift: %s vs %s", got.Version, lib.Version)
			}
		}
	})
}

func TestHG18Build36HeaderAndPathDetection(t *testing.T) {
	t.Parallel()
	root := t.TempDir()
	personDir := filepath.Join(root, "legacy")
	writeFile(t, filepath.Join(personDir, GenomeConfigFileName), []byte("[entry]\nname = \"Legacy Sample\"\n"))

	// BAM with hg18 chr1 length (247249719).
	writeFile(t, filepath.Join(personDir, "aligned.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:247249719\n"))
	writeFile(t, filepath.Join(personDir, "aligned.bam.bai"), []byte("BAI\x01"))

	// VCF declaring spaced "Build 36" in ##reference header.
	writeFile(t, filepath.Join(personDir, "calls.vcf"), []byte("##fileformat=VCFv4.2\n##reference=Homo sapiens Build 36\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"))

	for _, text := range []string{"Build 36", "build 36", "build_36", "NCBI 36", "NCBI36", "hg18.fa.gz"} {
		if got := BuildFromText(text); got != "hg18" {
			t.Fatalf("BuildFromText(%q) = %q, want hg18", text, got)
		}
	}

	svc := NewService(Options{AllowedRoots: []string{root}})
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	legacy := findPersonByName(t, lib, "Legacy Sample")
	bam := findFileByName(t, legacy.Files, "aligned.bam")
	if bam.Build != "hg18" {
		t.Fatalf("hg18 BAM build = %q, want hg18", bam.Build)
	}
	vcf := findFileByName(t, legacy.Files, "calls.vcf")
	if vcf.Build != "hg18" {
		t.Fatalf("Build 36 VCF build = %q, want hg18", vcf.Build)
	}
}

func TestScanHFASTARecognitionAndReadiness(t *testing.T) {
	root := t.TempDir()
	personDir := filepath.Join(root, "ada")
	writeFile(t, filepath.Join(personDir, GenomeConfigFileName), []byte("[entry]\nname = \"Ada Lovelace\"\n"))

	now := time.Now().Truncate(time.Second)
	past := now.Add(-2 * time.Hour)
	future := now.Add(2 * time.Second)

	// 1. BGZF chrM .hfna.gz inside WGSEv6/ with up-to-date .fai and .gzi -> present, OriginGenerated.
	genDir := filepath.Join(personDir, "WGSEv6")
	mtPath := filepath.Join(genDir, "ada_chrM.hfna.gz")
	mtHeader := ">chrM [LN=16569] [format=wgse-haploid-fasta/1] [assembly_type=haploid] [target=chrM] [reference=hs38] [caller=bcftools]\nGATCACAG\n"
	writeFile(t, mtPath, buildTestBGZF(t, []byte(mtHeader)))
	mtFai := mtPath + ".fai"
	mtGzi := mtPath + ".gzi"
	writeFile(t, mtFai, []byte("chrM\t16569\t120\t80\t81\n"))
	writeFile(t, mtGzi, []byte{0, 0, 0, 0, 0, 0, 0, 0})
	_ = os.Chtimes(mtFai, future, future)
	_ = os.Chtimes(mtGzi, future, future)

	// 2. BGZF chrY .hfna.bgz with hg38 chrY LN (no [reference=...]) and missing .gzi -> missing index, build inferred from LN.
	yPath := filepath.Join(personDir, "ada_chrY.hfna.bgz")
	yHeader := ">chrY [LN=57227415] [format=wgse-haploid-fasta/1] [assembly_type=haploid] [target=chrY]\nACGTACGT\n"
	writeFile(t, yPath, buildTestBGZF(t, []byte(yHeader)))
	writeFile(t, yPath+".fai", []byte("chrY\t57227415\t95\t80\t81\n"))

	// 3. Plain .hfna with stale .fai -> stale index, T2T build from chrY LN.
	plainPath := filepath.Join(personDir, "maternal.hfna")
	writeFile(t, plainPath, []byte(">chrY [LN=62460029] [assembly_type=haploid] [haplotype=paternal]\nACGT\n"))
	plainFai := plainPath + ".fai"
	writeFile(t, plainFai, []byte("chrY\t62460029\t70\t80\t81\n"))
	_ = os.Chtimes(plainFai, past, past)

	svc := NewService(Options{AllowedRoots: []string{root}})
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	ada := findPersonByName(t, lib, "Ada Lovelace")

	mtFile := findFileByName(t, ada.Files, "ada_chrM.hfna.gz")
	if mtFile.Kind != KindHFASTA || mtFile.Build != "hg38" || mtFile.Ref != "hs38" || mtFile.Caller != "bcftools" {
		t.Fatalf("unexpected chrM hFASTA: %+v", mtFile)
	}
	if mtFile.Origin != OriginGenerated {
		t.Fatalf("expected OriginGenerated for WGSEv6/ada_chrM.hfna.gz, got %q", mtFile.Origin)
	}
	if mtFile.Readiness == nil || mtFile.Readiness.Index != "present" {
		t.Fatalf("expected present index on ada_chrM.hfna.gz, got %+v", mtFile.Readiness)
	}

	yFile := findFileByName(t, ada.Files, "ada_chrY.hfna.bgz")
	if yFile.Kind != KindHFASTA || yFile.Build != "hg38" {
		t.Fatalf("unexpected chrY .hfna.bgz: %+v", yFile)
	}
	if yFile.Readiness == nil || yFile.Readiness.Index != "missing" {
		t.Fatalf("expected missing index when .gzi is absent, got %+v", yFile.Readiness)
	}

	plainFile := findFileByName(t, ada.Files, "maternal.hfna")
	if plainFile.Kind != KindHFASTA || plainFile.Build != "t2t" {
		t.Fatalf("unexpected plain .hfna: %+v", plainFile)
	}
	if plainFile.Readiness == nil || plainFile.Readiness.Index != "stale" {
		t.Fatalf("expected stale index on maternal.hfna, got %+v", plainFile.Readiness)
	}

	// Verify companion index helpers recognize .hfna sidecars.
	if got := companionIndexNamesForFile("ada_chrM.hfna.gz", KindHFASTA); len(got) != 2 || got[0] != "ada_chrM.hfna.gz.fai" || got[1] != "ada_chrM.hfna.gz.gzi" {
		t.Fatalf("unexpected companion indexes for .hfna.gz: %v", got)
	}
	if got := kindToCatalogRole(KindHFASTA); got != "fasta" {
		t.Fatalf("kindToCatalogRole(KindHFASTA) = %q, want fasta", got)
	}
}
