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
