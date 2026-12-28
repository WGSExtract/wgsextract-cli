package library

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func oversizedVariantHeader() inspectedFile {
	return inspectedFile{VariantHeader: &VariantHeader{Inputs: []string{strings.Repeat("&", 3<<20) + ".vcf", "small.vcf"}}}
}

func TestMarshalBoundedDiskCacheOversizedSingleHeader(t *testing.T) {
	payload := diskScanCachePayload{Headers: []diskHeaderEntry{{Info: oversizedVariantHeader()}}}
	data, fits := marshalBoundedDiskCache(&payload)
	if !fits || len(data) > maxDiskCacheBytes {
		t.Fatalf("last optional header not trimmed: fits=%v size=%d", fits, len(data))
	}
}

func TestOversizedDiskCacheDurableInvalidation(t *testing.T) {
	for _, scenario := range []string{"trimHeader", "unlinkOnOverflow"} {
		t.Run(scenario, func(t *testing.T) {
			root := realTempDir(t)
			path := filepath.Join(root, "Alice", "sample.vcf")
			writeFile(t, path, []byte("##fileformat=VCFv4.2\n"))
			opts := Options{AllowedRoots: []string{root}, CacheDir: realTempDir(t)}
			seed := NewService(opts)
			if _, err := seed.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
				t.Fatal(err)
			}
			if err := seed.Close(); err != nil {
				t.Fatal(err)
			}

			svc := NewService(opts)
			defer svc.Close()
			if svc.cache.warmSnapshot == nil {
				t.Fatal("expected a persisted snapshot before invalidation")
			}
			// Only synchronous invalidation may replace the original file during this test.
			svc.cache.onDirty = nil
			if scenario == "trimHeader" {
				svc.cache.putHeader(path, FileStamp{}, oversizedVariantHeader(), svc.observationNs())
			} else {
				// Unlike headers, VCF order records cannot be trimmed by the encoder.
				svc.cache.putVCFOrder(path, FileStamp{}, strings.Repeat("&", 3<<20), svc.observationNs())
			}
			if err := svc.invalidateCacheDurable(); err != nil {
				t.Fatal(err)
			}
			_, err := os.Stat(filepath.Join(opts.CacheDir, DiskCacheFilename))
			if scenario == "unlinkOnOverflow" && !os.IsNotExist(err) {
				t.Errorf("oversized flush did not unlink stale cache: %v", err)
			} else if scenario == "trimHeader" && err != nil {
				t.Errorf("expected rewritten cache after trimming: %v", err)
			}
			restart := NewService(opts)
			defer restart.Close()
			if restart.cache.warmSnapshot != nil {
				t.Error("restart restored a stale snapshot after durable invalidation")
			}
		})
	}
}
