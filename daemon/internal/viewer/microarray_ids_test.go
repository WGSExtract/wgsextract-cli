package viewer

import (
	"bytes"
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func vendorTableBytes(t *testing.T, text string) []byte {
	t.Helper()
	var b bytes.Buffer
	gz, err := gzip.NewWriterLevel(&b, gzip.NoCompression)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := gz.Write([]byte(text)); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	return b.Bytes()
}

func TestVendorNonRsCacheSameSizeSameMtimeEdit(t *testing.T) {
	path := filepath.Join(t.TempDir(), "All_SNPs_GRCh37_chr.tab.gz")
	before := vendorTableBytes(t, "chr1\t123\ti12345\nchr1\t456\trs123\n")
	after := vendorTableBytes(t, "chr1\t789\ti12345\nchr1\t456\trs123\n")
	if len(before) != len(after) {
		t.Fatal("fixture sizes differ")
	}
	stamp := time.Unix(1700000000, 0)
	write := func(data []byte) {
		t.Helper()
		if err := os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(path, stamp, stamp); err != nil {
			t.Fatal(err)
		}
	}
	write(before)
	first, err := loadVendorNonRsCache(path)
	if err != nil {
		t.Fatal(err)
	}
	if first.nonRs["i12345"].pos != 123 || len(first.nonRs) != 1 {
		t.Fatalf("initial table: %+v", first.nonRs)
	}
	cached, err := loadVendorNonRsCache(path)
	if err != nil || cached != first {
		t.Fatalf("unchanged table did not reuse parsed index: %v", err)
	}
	write(after)
	second, err := loadVendorNonRsCache(path)
	if err != nil {
		t.Fatal(err)
	}
	if second.nonRs["i12345"].pos != 789 {
		t.Fatalf("same-size same-mtime edit served stale coordinates: %+v", second.nonRs)
	}
	if first.nonRs["i12345"].pos != 123 {
		t.Fatal("published index was mutated")
	}
}

func TestVendorNonRsCacheRejectsChangedHandleStamp(t *testing.T) {
	for _, warm := range []bool{false, true} {
		t.Run(fmt.Sprint(warm), func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "table.gz")
			if err := os.WriteFile(path, vendorTableBytes(t, "chr1\t123\ti12345\n"), 0600); err != nil {
				t.Fatal(err)
			}
			if warm {
				if _, err := loadVendorNonRsCache(path); err != nil {
					t.Fatal(err)
				}
			}
			f, err := os.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			defer f.Close()
			meta, err := confined.FileHandleMeta(f)
			if err != nil {
				t.Fatal(err)
			}
			// Model a change after open but before validation, even on coarse clocks.
			meta.MtimeNs--
			got, err := loadVendorNonRsHandle(path, f, meta)
			if !errors.Is(err, confined.ErrFileBusy) || got != nil {
				t.Fatalf("changed handle was reused/published: %v, %v", got, err)
			}
		})
	}
}

func TestScanMicroarrayRsIDRejectsChangedHandleStamp(t *testing.T) {
	for _, query := range []string{"rs12345", "rs99999"} {
		for _, changed := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/changed=%t", query, changed), func(t *testing.T) {
				_, path := microarrayLookupTable(t)
				f, err := os.Open(path)
				if err != nil {
					t.Fatal(err)
				}
				defer f.Close()
				meta, err := confined.FileHandleMeta(f)
				if err != nil {
					t.Fatal(err)
				}
				if changed {
					// Model a change after open, even on coarse clocks.
					meta.MtimeNs--
				}
				hit, found, err := scanMicroarrayRsIDHandle(f, meta, query)
				if changed {
					if !errors.Is(err, confined.ErrFileBusy) || found || hit != (microarrayHit{}) {
						t.Fatalf("changed handle published a result: %+v, %t, %v", hit, found, err)
					}
				} else {
					want := microarrayHit{}
					if query == "rs12345" {
						want = microarrayHit{chrom: "chr1", pos: 123}
					}
					if err != nil || found != (query == "rs12345") || hit != want {
						t.Fatalf("unchanged handle: %+v, %t, %v", hit, found, err)
					}
				}
			})
		}
	}
}

func TestVendorNonRsCacheRejectsCorruptReplacement(t *testing.T) {
	path := filepath.Join(t.TempDir(), "table.gz")
	raw := vendorTableBytes(t, "chr1\t123\ti12345\n")
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadVendorNonRsCache(path); err != nil {
		t.Fatal(err)
	}
	raw[len(raw)-8] ^= 1 // gzip CRC
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := loadVendorNonRsCache(path); err == nil {
		t.Fatal("corrupt table reused cached coordinates")
	}
}

func BenchmarkVendorNonRsCacheWarm(b *testing.B) {
	// Representative vendor-map cardinality, not a full installed table. Warm
	// lookups fingerprint the compressed bytes without rebuilding the map.
	path := filepath.Join(b.TempDir(), "table.gz")
	f, err := os.Create(path)
	if err != nil {
		b.Fatal(err)
	}
	gz := gzip.NewWriter(f)
	for i := 0; i < 126000; i++ {
		if _, err := fmt.Fprintf(gz, "chr1\t%d\ti%d\n", i+1, i+100000); err != nil {
			b.Fatal(err)
		}
	}
	if _, err := io.Copy(gz, strings.NewReader("chr1\t1\trs1\n")); err != nil {
		b.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		b.Fatal(err)
	}
	if err := f.Close(); err != nil {
		b.Fatal(err)
	}
	if _, err := loadVendorNonRsCache(path); err != nil {
		b.Fatal(err)
	}
	b.ResetTimer()
	for b.Loop() {
		if _, err := loadVendorNonRsCache(path); err != nil {
			b.Fatal(err)
		}
	}
}

func microarrayLookupTable(t *testing.T) (string, string) {
	t.Helper()
	root := t.TempDir()
	path := filepath.Join(root, "microarray", "all_sites", "All_SNPs_GRCh37_chr.tab.gz")
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, vendorTableBytes(t, "chr1\t123\ti12345\nchr1\t123\trs12345\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return root, path
}

func TestLookupMicroarrayIDUnavailableTable(t *testing.T) {
	for _, failure := range []error{confined.ErrOnlineOnly, confined.ErrFileBusy} {
		t.Run(failure.Error(), func(t *testing.T) {
			root, _ := microarrayLookupTable(t)
			reference := map[string]int64{"chr1": 1000}
			if got := LookupMicroarrayID("hg19", reference, "i12345", []string{root}); got.Locus != "chr1:73-173" || got.Problem != "" {
				t.Fatalf("resident lookup: %+v", got)
			}
			if got := LookupMicroarrayID("hg19", reference, "i99999", []string{root}); got.Problem != "rsidNotFound" {
				t.Fatalf("missing marker: %+v", got)
			}
			// Inject a platform read failure at the existing no-recall boundary, not
			// at the loader, so the public lookup must distinguish failure from absence.
			defer dataless.SetThreadPolicyHookForTest(func(_ int32, _ func() error) error {
				return fmt.Errorf("read table: %w", failure)
			})()
			if got := LookupMicroarrayID("hg19", reference, "i12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
				t.Fatalf("failed table load reported as marker absence: %+v", got)
			}
		})
	}
}

// secondPassVendorTable models a same-stamp edit between the fingerprint and
// parse reads without changing a real handle's metadata or requiring a race.
type secondPassVendorTable struct {
	before, after *bytes.Reader
	passes        int
}

func (r *secondPassVendorTable) ReadAt(p []byte, off int64) (int, error) {
	if off == 0 {
		r.passes++
	}
	if r.passes == 1 {
		return r.before.ReadAt(p, off)
	}
	return r.after.ReadAt(p, off)
}

func TestVendorNonRsEntryRejectsDifferentParseBytes(t *testing.T) {
	path := filepath.Join(t.TempDir(), "table.gz")
	before := vendorTableBytes(t, "chr1\t123\ti12345\n")
	after := vendorTableBytes(t, "chr1\t789\ti12345\n")
	if len(before) != len(after) {
		t.Fatal("fixture sizes differ")
	}
	stable, err := readVendorNonRsEntry(path, bytes.NewReader(before), int64(len(before)))
	if err != nil || stable.nonRs["i12345"].pos != 123 {
		t.Fatalf("unchanged bytes: %v, %v", stable, err)
	}
	changing := &secondPassVendorTable{before: bytes.NewReader(before), after: bytes.NewReader(after)}
	got, err := readVendorNonRsEntry(path, changing, int64(len(before)))
	if changing.passes != 2 {
		t.Fatalf("expected fingerprint then parse, got %d passes", changing.passes)
	}
	if !errors.Is(err, confined.ErrFileBusy) || got != nil {
		t.Fatalf("different parse bytes accepted under first digest: %v, %v", got, err)
	}
}

func TestLookupMicroarrayRsIDUnavailableTable(t *testing.T) {
	for _, failure := range []error{confined.ErrOnlineOnly, confined.ErrFileBusy} {
		t.Run(failure.Error(), func(t *testing.T) {
			root, _ := microarrayLookupTable(t)
			reference := map[string]int64{"chr1": 1000}
			if got := LookupMicroarrayID("hg19", reference, "RS12345", []string{root}); got.Locus != "chr1:73-173" || got.Rsid != "RS12345" || got.Problem != "" {
				t.Fatalf("resident lookup: %+v", got)
			}
			if got := LookupMicroarrayID("hg19", reference, "rs99999", []string{root}); got.Problem != "rsidNotFound" {
				t.Fatalf("missing rsID: %+v", got)
			}
			// A refusal at the no-recall boundary must prevent the read callback.
			calls := 0
			defer dataless.SetThreadPolicyHookForTest(func(policy int32, _ func() error) error {
				calls++
				if policy != dataless.IOPolMaterializeDatalessFilesOff {
					t.Errorf("table read requested materialization policy %d", policy)
				}
				return fmt.Errorf("read table: %w", failure)
			})()
			if got := LookupMicroarrayID("hg19", reference, "rs12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
				t.Fatalf("failed table scan reported as rsID absence or hit: %+v", got)
			}
			if calls != 1 {
				t.Fatalf("expected one no-recall boundary call, got %d", calls)
			}
		})
	}
}

func TestLookupMicroarrayRsIDCorruptTable(t *testing.T) {
	for _, failure := range []string{"header", "checksum", "truncated", "scanner"} {
		t.Run(failure, func(t *testing.T) {
			root, path := microarrayLookupTable(t)
			raw := vendorTableBytes(t, "chr1\t123\trs12345\n")
			switch failure {
			case "header":
				raw[0] ^= 1
			case "checksum":
				raw[len(raw)-8] ^= 1
			case "truncated":
				raw = raw[:len(raw)-4]
			case "scanner":
				raw = vendorTableBytes(t, strings.Repeat("x", 1024*1024+1))
			}
			if err := os.WriteFile(path, raw, 0600); err != nil {
				t.Fatal(err)
			}
			if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "rs99999", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
				t.Fatalf("failed scan reported as rsID absence: %+v", got)
			}
		})
	}
}

func TestLookupMicroarrayRsIDRejectsBufferedGzipErrorAfterMatch(t *testing.T) {
	for _, trailingNewline := range []bool{false, true} {
		for _, damage := range []string{"checksum", "truncated"} {
			t.Run(fmt.Sprintf("%s/newline=%t", damage, trailingNewline), func(t *testing.T) {
				root, path := microarrayLookupTable(t)
				text := "chr1\t123\trs12345"
				if trailingNewline {
					text += "\nchr1\t456\trs54321\n"
				}
				raw := vendorTableBytes(t, text)
				if err := os.WriteFile(path, raw, 0600); err != nil {
					t.Fatal(err)
				}
				reference := map[string]int64{"chr1": 1000}
				if got := LookupMicroarrayID("hg19", reference, "RS12345", []string{root}); got.Problem != "" || got.Locus != "chr1:73-173" || got.Rsid != "RS12345" {
					t.Fatalf("valid matching table: %+v", got)
				}
				if damage == "checksum" {
					raw[len(raw)-8] ^= 1
				} else {
					raw = raw[:len(raw)-4]
				}
				if err := os.WriteFile(path, raw, 0600); err != nil {
					t.Fatal(err)
				}
				if got := LookupMicroarrayID("hg19", reference, "RS12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
					t.Fatalf("matching row hid a gzip read error: %+v", got)
				}
			})
		}
	}
}

func TestLookupMicroarrayRsIDResidentTable(t *testing.T) {
	for _, query := range []string{"rs12345", "RS12345", "rs99999"} {
		t.Run(query, func(t *testing.T) {
			root, _ := microarrayLookupTable(t)
			got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, query, []string{root})
			if query == "rs99999" {
				if got.Problem != "rsidNotFound" || got.Locus != "" {
					t.Fatalf("completed scan miss: %+v", got)
				}
			} else if got.Problem != "" || got.Locus != "chr1:73-173" || got.Rsid != query {
				t.Fatalf("resident scan hit: %+v", got)
			}
		})
	}
}

func TestLookupMicroarrayRsIDInvalidPosition(t *testing.T) {
	for _, position := range []string{"invalid", "", " ", "0", "-1", "9223372036854775808"} {
		t.Run(position, func(t *testing.T) {
			root, path := microarrayLookupTable(t)
			if err := os.WriteFile(path, vendorTableBytes(t, "chr1\t"+position+"\trs12345\n"), 0600); err != nil {
				t.Fatal(err)
			}
			if got := LookupMicroarrayID("hg19", map[string]int64{"chr1": 1000}, "rs12345", []string{root}); got.Problem != "rsidSearchUnavailable" || got.Locus != "" {
				t.Fatalf("invalid position reported as absence or hit: %+v", got)
			}
		})
	}
}
