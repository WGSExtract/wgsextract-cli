package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

func settledVCFStamp(t *testing.T, path string) FileStamp {
	t.Helper()
	meta, err := confined.StatPath(path, false)
	if err != nil {
		t.Fatal(err)
	}
	return stampFromMeta(meta)
}
func gzipVCFBytes(t *testing.T, data []byte) []byte {
	t.Helper()
	var out bytes.Buffer
	gz := gzip.NewWriter(&out)
	if _, err := gz.Write(data); err != nil {
		t.Fatal(err)
	}
	if err := gz.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}
func TestVCFOrderCacheCompletion(t *testing.T) {
	for _, tc := range []struct {
		name    string
		raw     []byte
		missing bool
		cached  bool
	}{
		{name: "budget", raw: gzipVCFBytes(t, bytes.Repeat([]byte("#padding\n"), int(vcfCopyCheckBytes/9)+10)), cached: true},
		{name: "bad_header", raw: []byte("not gzip"), cached: true},
		{name: "truncated_gzip", raw: []byte{31, 139, 8}, cached: true},
		{name: "bad_checksum", raw: func() []byte { b := gzipVCFBytes(t, []byte("#header\n")); b[len(b)-8] ^= 1; return b }(), cached: true},
		{name: "missing", missing: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := realTempDir(t)
			path := filepath.Join(root, "sample.vcf.gz")
			writeFile(t, path, tc.raw)
			stamp := settledVCFStamp(t, path)
			if tc.missing {
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
			}
			svc := NewService(Options{AllowedRoots: []string{root}})
			svc.observationClockNs = func() int64 { return time.Now().Add(time.Hour).UnixNano() }
			file := LibraryFile{ID: PathID(path), Name: filepath.Base(path), Kind: KindVCF, Status: StatusReady}
			svc.applyHeaderFactsAndReadiness(&file, cachedFileEntry{Name: file.Name, Path: path, Stamp: stamp, Inspected: inspectedFile{Kind: KindVCF, Indexable: true}}, nil, []string{root}, false, VariantVerdictsSnapshot{})
			_, cached := svc.cache.getVCFOrder(path, stamp)
			if cached != tc.cached {
				t.Fatalf("cached=%v want %v; readiness=%+v", cached, tc.cached, file.Readiness)
			}
			if tc.cached && file.Readiness.IndexBlocker != "" {
				t.Fatalf("repeatable probe skip blocks indexing: %+v", file.Readiness)
			}
		})
	}
}
func TestVCFCopyCachesCompletedOutcomes(t *testing.T) {
	for _, tc := range []struct {
		name string
		raw  []byte
	}{
		{"prefix", gzipVCFBytes(t, []byte("#"))}, {"longer", gzipVCFBytes(t, []byte("#source\nextra"))}, {"corrupt", []byte("bad gzip")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			root := realTempDir(t)
			src := filepath.Join(root, "sample.vcf")
			dest := vcfCopyDestination(src)
			writeFile(t, src, []byte("#source\n"))
			writeFile(t, dest, tc.raw)
			stamps := map[string]FileStamp{"src": settledVCFStamp(t, src), "dest": settledVCFStamp(t, dest)}
			svc := NewService(Options{AllowedRoots: []string{root}})
			svc.observationClockNs = func() int64 { return time.Now().Add(time.Hour).UnixNano() }
			files := []LibraryFile{{ID: "src", Kind: KindVCF, Readiness: &LibraryReadiness{PlainVCF: true}}, {ID: "dest", Kind: KindVCF, Status: StatusReady, Readiness: &LibraryReadiness{Index: "missing"}}}
			svc.relateVCFCopies(context.Background(), files, map[string]string{"src": src, "dest": dest}, stamps, false, dataless.IsOnlineOnlyPath)
			same, cached := svc.cache.getVCFCopy(vcfCopyCacheKey{SourcePath: src, CopyPath: dest, SourceStamp: stamps["src"], CopyStamp: stamps["dest"]})
			if same || !cached {
				t.Fatalf("same=%v cached=%v", same, cached)
			}
		})
	}
}

// Closing the real file at the tail seek produces a real descriptor error after a readable header.
type closeAtTail struct{ *os.File }

func (f closeAtTail) Seek(offset int64, whence int) (int64, error) {
	if whence == io.SeekEnd {
		_ = f.File.Close()
	}
	return f.File.Seek(offset, whence)
}
func TestUnverifiedVCFTrailerIsNotIndexableOrCached(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, "sample.vcf.gz")
	raw := makeBGZFBlock([]byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tC\t.\t.\t.\n"), true)
	writeFile(t, path, raw)
	stamp := settledVCFStamp(t, path)
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	info := inspectVCF(closeAtTail{f}, KindVCF, "sample.vcf.gz", int64(len(raw)))
	if info.VariantProblem == "" || info.Indexable {
		t.Errorf("unverified trailer can be indexed: %+v", info)
	}
	svc := NewService(Options{AllowedRoots: []string{root}})
	svc.cache.putHeader(path, stamp, info, time.Now().Add(time.Hour).UnixNano())
	if _, cached := svc.cache.getHeader(path, stamp); cached {
		t.Fatal("unverified trailer cached")
	}
	f, err = os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	healthy := inspectVCF(f, KindVCF, "sample.vcf.gz", int64(len(raw)))
	if !healthy.Indexable || healthy.VariantProblem != "" {
		t.Fatalf("healthy retry failed: %+v", healthy)
	}
}

func TestVCFOrderRealReadErrorIsIncomplete(t *testing.T) {
	path := filepath.Join(realTempDir(t), "sample.vcf.gz")
	writeFile(t, path, gzipVCFBytes(t, []byte("#header\n")))
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	_, _, completed := checkVCFOrderHandleResult(f, 100, true)
	if completed {
		t.Fatal("closed descriptor treated as completed order probe")
	}
}
func TestVCFCopyOnlineRefusalIsNotCached(t *testing.T) {
	root := realTempDir(t)
	src := filepath.Join(root, "sample.vcf")
	dest := vcfCopyDestination(src)
	writeFile(t, src, []byte("#source\n"))
	writeFile(t, dest, gzipVCFBytes(t, []byte("#source\n")))
	stamps := map[string]FileStamp{"src": settledVCFStamp(t, src), "dest": settledVCFStamp(t, dest)}
	svc := NewService(Options{AllowedRoots: []string{root}})
	svc.observationClockNs = func() int64 { return time.Now().Add(time.Hour).UnixNano() }
	files := []LibraryFile{{ID: "src", Kind: KindVCF, Readiness: &LibraryReadiness{PlainVCF: true}}, {ID: "dest", Kind: KindVCF, Status: StatusReady, Readiness: &LibraryReadiness{Index: "missing"}}}
	svc.relateVCFCopies(context.Background(), files, map[string]string{"src": src, "dest": dest}, stamps, true, func(context.Context, string) (bool, error) { return true, nil })
	if _, cached := svc.cache.getVCFCopy(vcfCopyCacheKey{SourcePath: src, CopyPath: dest, SourceStamp: stamps["src"], CopyStamp: stamps["dest"]}); cached {
		t.Fatal("online-only refusal cached")
	}
}
