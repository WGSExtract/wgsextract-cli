package hts

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func repoRoot(t *testing.T) string {
	t.Helper()
	_, file, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("runtime.Caller failed")
	}
	// daemon/internal/hts/hts_test.go -> repo root is 3 levels above daemon/
	root := filepath.Clean(filepath.Join(filepath.Dir(file), "..", "..", ".."))
	if _, err := os.Stat(filepath.Join(root, "gui", "app", "tests", "fixtures")); err == nil {
		return root
	}
	if wd, err := os.Getwd(); err == nil {
		for dir := wd; ; dir = filepath.Dir(dir) {
			if _, serr := os.Stat(filepath.Join(dir, "gui", "app", "tests", "fixtures")); serr == nil {
				return dir
			}
			if parent := filepath.Dir(dir); parent == dir {
				break
			}
		}
	}
	return root
}

// buildBGZF wraps payload in a valid RFC1952 BGZF block (with BC\x02\x00 FEXTRA subfield)
// plus the standard 28-byte empty BGZF EOF block.
func buildBGZF(t *testing.T, payload []byte) []byte {
	t.Helper()
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	// Placeholder BC subfield; we patch BSIZE once compressed bytes are written.
	gz.Header.Extra = []byte{'B', 'C', 2, 0, 0, 0}
	if _, err := gz.Write(payload); err != nil {
		t.Fatalf("gzip write: %v", err)
	}
	if err := gz.Close(); err != nil {
		t.Fatalf("gzip close: %v", err)
	}
	block := buf.Bytes()
	// Patch BSIZE = len(block) - 1 at offset 16..18 (10-byte gzip hdr + 2-byte XLEN + 4-byte BC\x02\x00).
	binary.LittleEndian.PutUint16(block[16:18], uint16(len(block)-1))

	// Standard 28-byte BGZF EOF marker.
	eofBlock := []byte{
		0x1f, 0x8b, 0x08, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff,
		0x06, 0x00, 0x42, 0x43, 0x02, 0x00, 0x1b, 0x00, 0x03, 0x00,
		0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
	}
	return append(block, eofBlock...)
}

func buildBAMBytes(t *testing.T, samText string, binaryRefs []struct {
	name string
	len  int32
}) []byte {
	t.Helper()
	var raw bytes.Buffer
	raw.WriteString("BAM\x01")
	_ = binary.Write(&raw, binary.LittleEndian, int32(len(samText)))
	raw.WriteString(samText)
	_ = binary.Write(&raw, binary.LittleEndian, int32(len(binaryRefs)))
	for _, ref := range binaryRefs {
		nameBytes := append([]byte(ref.name), 0)
		_ = binary.Write(&raw, binary.LittleEndian, int32(len(nameBytes)))
		raw.Write(nameBytes)
		_ = binary.Write(&raw, binary.LittleEndian, ref.len)
	}
	return buildBGZF(t, raw.Bytes())
}

func TestSniffBAMBGZFTextAndBinaryDict(t *testing.T) {
	// Case 1: BAM with @SQ and @RG in SAM header text.
	samText := "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n@RG\tID:rg1\tSM:HG002\n"
	bamData := buildBAMBytes(t, samText, []struct {
		name string
		len  int32
	}{{"chr1", 248956422}})

	info, err := SniffReader(bytes.NewReader(bamData), DefaultHeaderLimit)
	if err != nil {
		t.Fatalf("SniffReader BAM: %v", err)
	}
	if info.Format != FormatBAM || !info.Compressed || !info.BGZF {
		t.Fatalf("unexpected BAM flags: %+v", info)
	}
	if info.Contigs["chr1"] != 248956422 {
		t.Fatalf("unexpected BAM contigs: %+v", info.Contigs)
	}
	if len(info.Samples) != 1 || info.Samples[0] != "HG002" {
		t.Fatalf("unexpected BAM samples: %+v", info.Samples)
	}

	// Case 2: BAM without @SQ in SAM text -> binary dictionary fallback.
	bamBinaryOnly := buildBAMBytes(t, "@HD\tVN:1.6\n", []struct {
		name string
		len  int32
	}{{"chrM", 16569}})
	info2, err := SniffReader(bytes.NewReader(bamBinaryOnly), DefaultHeaderLimit)
	if err != nil {
		t.Fatalf("SniffReader BAM binary dict: %v", err)
	}
	if info2.Contigs["chrM"] != 16569 {
		t.Fatalf("expected binary dict fallback chrM=16569, got %+v", info2.Contigs)
	}
}

func TestSniffRealRepoFixtures(t *testing.T) {
	root := repoRoot(t)

	// 1. Real CRAM 3.x fixture: gui/app/tests/fixtures/viewer-bgzf/single.cram
	cramPath := filepath.Join(root, "gui", "app", "tests", "fixtures", "viewer-bgzf", "single.cram")
	cramInfo, err := SniffFile(cramPath)
	if err != nil {
		t.Fatalf("SniffFile single.cram: %v", err)
	}
	if cramInfo.Format != FormatCRAM || cramInfo.Contigs["chr1"] != 1200 {
		t.Fatalf("unexpected single.cram info: %+v", cramInfo)
	}
	if !strings.Contains(cramInfo.HeaderText, "@HD\tVN:1.6\tSO:coordinate") {
		t.Fatalf("unexpected single.cram header text: %q", cramInfo.HeaderText)
	}

	// 2. Real Ultima CRAM 3.1 fixture (base64 encoded in tests/fixtures/ultima-tp-rans.cram.b64)
	b64Bytes, err := os.ReadFile(filepath.Join(root, "tests", "fixtures", "ultima-tp-rans.cram.b64"))
	if err != nil {
		t.Fatalf("read ultima-tp-rans.cram.b64: %v", err)
	}
	cramRaw, err := base64.StdEncoding.DecodeString(strings.Join(strings.Fields(string(b64Bytes)), ""))
	if err != nil {
		t.Fatalf("decode ultima CRAM base64: %v", err)
	}
	ultimaInfo, err := SniffReader(bytes.NewReader(cramRaw), DefaultHeaderLimit)
	if err != nil {
		t.Fatalf("SniffReader ultima CRAM: %v", err)
	}
	if ultimaInfo.Format != FormatCRAM || ultimaInfo.CRAMVersion != "3.1" || ultimaInfo.Contigs["chr1"] != 1000 {
		t.Fatalf("unexpected ultima CRAM info: %+v", ultimaInfo)
	}

	// 3. Real gzipped/BGZF VCF fixture: tests/fixtures/pharmcat_hg002/hg002_pgx.vcf.gz
	vcfGzPath := filepath.Join(root, "tests", "fixtures", "pharmcat_hg002", "hg002_pgx.vcf.gz")
	vcfGzInfo, err := SniffFile(vcfGzPath)
	if err != nil {
		t.Fatalf("SniffFile hg002_pgx.vcf.gz: %v", err)
	}
	if vcfGzInfo.Format != FormatVCF || !vcfGzInfo.Compressed || vcfGzInfo.Contigs["chr1"] != 248956422 {
		t.Fatalf("unexpected hg002_pgx.vcf.gz info: %+v", vcfGzInfo)
	}
	if len(vcfGzInfo.Samples) == 0 {
		t.Fatalf("expected sample names in hg002_pgx.vcf.gz, got %+v", vcfGzInfo.Samples)
	}

	// 4. Real plain VCF fixture: tests/fixtures/ont_hg002/truth_small.vcf
	vcfPath := filepath.Join(root, "tests", "fixtures", "ont_hg002", "truth_small.vcf")
	vcfInfo, err := SniffFile(vcfPath)
	if err != nil {
		t.Fatalf("SniffFile truth_small.vcf: %v", err)
	}
	if vcfInfo.Format != FormatVCF || vcfInfo.Compressed || vcfInfo.Contigs["chr20"] != 12000 {
		t.Fatalf("unexpected truth_small.vcf metadata: %+v", vcfInfo)
	}
	if len(vcfInfo.Samples) != 1 || vcfInfo.Samples[0] != "HG002" {
		t.Fatalf("unexpected truth_small.vcf samples: %+v", vcfInfo.Samples)
	}

	// 5. Real gzipped FASTQ fixture: tests/fixtures/ont_hg002/reads.fastq.gz
	fqPath := filepath.Join(root, "tests", "fixtures", "ont_hg002", "reads.fastq.gz")
	fqInfo, err := SniffFile(fqPath)
	if err != nil {
		t.Fatalf("SniffFile reads.fastq.gz: %v", err)
	}
	if fqInfo.Format != FormatFASTQ || !fqInfo.Compressed || fqInfo.FASTQFirstRead == "" || fqInfo.FASTQReadLength <= 0 {
		t.Fatalf("unexpected reads.fastq.gz info: %+v", fqInfo)
	}
}

func TestSniffGzipDecompressedBudgetEnforcedBeforeAllocation(t *testing.T) {
	// Build a highly compressible 4 MiB single-line gzip stream with NO newline.
	// The compressed size is tiny (~5 KiB), well under rawBudget, so only a limit
	// on the decompressed reader stops bufio.Reader.ReadString before inflating all 4 MiB.
	// RFC 1952 multistream concatenation avoids compressing 4 MiB twice at default level.
	const chunkSize = 64 << 10
	const totalChunks = (4 << 20) / chunkSize
	chunkA := bytes.Repeat([]byte{'A'}, chunkSize)
	var repeatedMember bytes.Buffer
	gzA, err := gzip.NewWriterLevel(&repeatedMember, gzip.BestSpeed)
	if err != nil {
		t.Fatalf("gzip NewWriterLevel: %v", err)
	}
	if _, err := gzA.Write(chunkA); err != nil {
		t.Fatalf("gzip write chunk: %v", err)
	}
	if err := gzA.Close(); err != nil {
		t.Fatalf("gzip close chunk: %v", err)
	}
	repeatedBytes := repeatedMember.Bytes()

	for _, tc := range []struct {
		name   string
		prefix byte
	}{
		{name: "vcf_gzip_bomb", prefix: '#'},
		{name: "fastq_gzip_bomb", prefix: '@'},
	} {
		t.Run(tc.name, func(t *testing.T) {
			firstChunk := make([]byte, chunkSize)
			copy(firstChunk, chunkA)
			firstChunk[0] = tc.prefix
			var compressed bytes.Buffer
			gz, err := gzip.NewWriterLevel(&compressed, gzip.BestSpeed)
			if err != nil {
				t.Fatalf("gzip NewWriterLevel: %v", err)
			}
			if _, err := gz.Write(firstChunk); err != nil {
				t.Fatalf("gzip write: %v", err)
			}
			if err := gz.Close(); err != nil {
				t.Fatalf("gzip close: %v", err)
			}
			for i := 1; i < totalChunks; i++ {
				compressed.Write(repeatedBytes)
			}

			// Track allocation / read stops at limit=4096 bytes.
			var allocs float64
			const limit = 4096
			_, err = SniffReader(bytes.NewReader(compressed.Bytes()), limit)
			if !errors.Is(err, ErrHeaderLimit) {
				t.Fatalf("expected ErrHeaderLimit, got %v", err)
			}
			// Verify the decompressed bytes read are bounded near limit (not 4 MiB).
			var mBefore, mAfter runtime.MemStats
			runtime.GC()
			runtime.ReadMemStats(&mBefore)
			_, err = SniffReader(bytes.NewReader(compressed.Bytes()), limit)
			runtime.ReadMemStats(&mAfter)
			if !errors.Is(err, ErrHeaderLimit) {
				t.Fatalf("expected ErrHeaderLimit on second pass, got %v", err)
			}
			allocs = float64(mAfter.TotalAlloc - mBefore.TotalAlloc)
			// Without capping the decompressed reader, ReadString allocates >= 4 MiB.
			if allocs > 1<<20 {
				t.Fatalf("gzip text sniffer allocated %.0f bytes (> 1 MiB) for limit=%d", allocs, limit)
			}
		})
	}
}

func TestSniffFileRefusesOnlineOnlyWithoutOpeningBody(t *testing.T) {
	dir := t.TempDir()
	vcfPath := filepath.Join(dir, "cloud.vcf")
	vcfContent := "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
	if err := os.WriteFile(vcfPath, []byte(vcfContent), 0o600); err != nil {
		t.Fatalf("write temp vcf: %v", err)
	}

	t.Run("online_only_refused_before_open", func(t *testing.T) {
		openCalls := 0
		var checkedPath string
		restore := setSniffHooksForTest(
			func(_ context.Context, p string) (bool, error) {
				checkedPath = p
				return true, nil
			},
			func(p string) (*os.File, error) {
				openCalls++
				return os.Open(p)
			},
		)
		defer restore()

		info, err := SniffFile(vcfPath)
		if !errors.Is(err, ErrOnlineOnly) {
			t.Fatalf("expected ErrOnlineOnly, got info=%+v err=%v", info, err)
		}
		if checkedPath != vcfPath {
			t.Fatalf("IsOnlineOnlyPath checked %q, want %q", checkedPath, vcfPath)
		}
		if openCalls != 0 {
			t.Fatalf("file body was opened %d times for online-only placeholder; want 0", openCalls)
		}
	})

	t.Run("metadata_probe_error_refused_before_open", func(t *testing.T) {
		openCalls := 0
		probeErr := errors.New("cloud metadata probe failed")
		restore := setSniffHooksForTest(
			func(_ context.Context, _ string) (bool, error) {
				return false, probeErr
			},
			func(p string) (*os.File, error) {
				openCalls++
				return os.Open(p)
			},
		)
		defer restore()

		if _, err := SniffFile(vcfPath); !errors.Is(err, probeErr) {
			t.Fatalf("expected probeErr, got %v", err)
		}
		if openCalls != 0 {
			t.Fatalf("file body was opened %d times after probe error; want 0", openCalls)
		}
	})

	t.Run("local_file_opens_and_sniffs", func(t *testing.T) {
		openCalls := 0
		restore := setSniffHooksForTest(
			func(_ context.Context, _ string) (bool, error) {
				return false, nil
			},
			func(p string) (*os.File, error) {
				openCalls++
				return os.Open(p)
			},
		)
		defer restore()

		info, err := SniffFile(vcfPath)
		if err != nil {
			t.Fatalf("SniffFile local vcf: %v", err)
		}
		if openCalls != 1 {
			t.Fatalf("expected 1 open call for local file, got %d", openCalls)
		}
		if info.Format != FormatVCF || info.Contigs["chr1"] != 1000 {
			t.Fatalf("unexpected local vcf metadata: %+v", info)
		}
	})
}

func TestSniffRejectsWhitespaceFASTQIdentifier(t *testing.T) {
	_, err := SniffReader(strings.NewReader("@   \nAC\n+\nII\n"), DefaultHeaderLimit)
	if !errors.Is(err, ErrUnrecognizedFormat) {
		t.Fatalf("expected unrecognized FASTQ, got %v", err)
	}
}

func TestSniffVCFContigExactKeys(t *testing.T) {
	header := "##fileformat=VCFv4.2\n##contig=<OtherID=wrong,Otherlength=77,ID=chr1,length=100>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
	info, err := SniffReader(strings.NewReader(header), DefaultHeaderLimit)
	if err != nil {
		t.Fatal(err)
	}
	if len(info.Contigs) != 1 || info.Contigs["chr1"] != 100 {
		t.Fatalf("wrong contig metadata: %v", info.Contigs)
	}
}

func TestVCFContigQuotedFieldsDoNotSupplyKeys(t *testing.T) {
	for _, fields := range []string{
		`ID=chr1,length=100,description="x,ID=old,length=77,y"`,
		`description="x,ID=old,length=77,y",ID=chr1,length=100`,
	} {
		got := ParseVCFContigs("##contig=<" + fields + ">\n")
		if len(got) != 1 || got["chr1"] != 100 {
			t.Errorf("fields %s gave %v", fields, got)
		}
	}
}
