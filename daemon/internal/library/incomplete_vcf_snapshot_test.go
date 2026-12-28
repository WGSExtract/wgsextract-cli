package library

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const retryVCFHeader = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tC\t.\t.\t.\n"

func TestIncompleteTrailerRescansAllLocations(t *testing.T) {
	for _, location := range []string{"root", "child", "saved", "published"} {
		t.Run(location, func(t *testing.T) {
			root := realTempDir(t)
			dir := root
			if location == "child" {
				dir = filepath.Join(root, "child")
			}
			if location == "saved" {
				dir = filepath.Join(root, ".hidden")
			}
			path := filepath.Join(dir, "sample.vcf.gz")
			raw := makeBGZFBlock([]byte(retryVCFHeader), true)
			writeFile(t, path, raw)
			opts := Options{AllowedRoots: []string{root}, Workers: 1, CacheDir: realTempDir(t)}
			if location == "child" {
				opts.Workers = 2
				if err := os.Mkdir(filepath.Join(root, "other"), 0700); err != nil {
					t.Fatal(err)
				}
			}
			if location == "saved" {
				opts.RegistryPath = filepath.Join(realTempDir(t), "library.json")
				data, _ := json.Marshal(RegistryFile{Visibility: map[string]RegistryVisEntry{PathID(path): {Location: path}}})
				writeFile(t, opts.RegistryPath, data)
			}
			svc := NewService(opts)
			defer svc.Close()
			useSettledObservationClock(svc)
			calls := 0
			svc.inspectFile = func(parent *os.File, parentName, name string, meta confined.FileMeta, kind FileKind, needs bool) (inspectedFile, error) {
				if filepath.Join(parent.Name(), name) == path {
					calls++
					if calls == 1 {
						f, err := os.Open(path)
						if err != nil {
							t.Fatal(err)
						}
						return inspectVCF(closeAtTail{f}, kind, name, meta.Size), nil
					}
				}
				return inspectChildFile(parent, parentName, name, meta, kind, needs)
			}
			first, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if retryFile(t, first, path).Readiness.VariantProblem == "" {
				t.Fatalf("first scan should report trailer failure: %+v", first)
			}
			if svc.cache.published == nil {
				t.Fatal("file-local failure prevented publication")
			}
			// Isolate stamp-validation from the assembly-level retry bit so both guards
			// are independently covered.
			if location == "published" {
				svc.cache.published.checksIncomplete = false
			}
			// Exercise the full snapshot retry, not just its header-cache entry.
			second, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if calls != 2 || retryFile(t, second, path).Readiness.VariantProblem != "" {
				t.Fatalf("incomplete result reused: calls=%d, second=%+v", calls, second)
			}
		})
	}
}

func TestIncompleteOrderRescansAndDoesNotPersistSnapshot(t *testing.T) {
	root := realTempDir(t)
	path := filepath.Join(root, "sample.vcf.gz")
	writeFile(t, path, makeBGZFBlock([]byte(retryVCFHeader), true))
	svc := NewService(Options{AllowedRoots: []string{root}, CacheDir: realTempDir(t)})
	defer svc.Close()
	useSettledObservationClock(svc)
	calls := 0
	svc.checkVCFOrder = func(path string, st FileStamp, compressed bool) (string, bool) {
		calls++
		if calls == 1 {
			f, err := os.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			_ = f.Close()
			problem, _, completed := checkVCFOrderHandleResult(f, st.Size, compressed)
			return problem, completed
		}
		return checkVCFOrderOnDisk(path, st, compressed)
	}
	first, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if retryFile(t, first, path).Readiness.IndexBlocker == "" {
		t.Fatal("fixture did not fail order probe")
	}
	payload, _ := svc.buildDiskCachePayload()
	if payload.LastSnapshot != nil {
		t.Fatal("incomplete snapshot saved to disk")
	}
	second, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if calls != 2 || retryFile(t, second, path).Readiness.IndexBlocker != "" {
		t.Fatalf("order failure reused: calls=%d readiness=%+v", calls, retryFile(t, second, path).Readiness)
	}
}

// Read the requested prefix from a real file, then make the next read fail with a
// real closed-descriptor error. No fabricated I/O exception is involved.
type closeAfterPrefix struct {
	*os.File
	left int
}

func (f *closeAfterPrefix) Read(p []byte) (int, error) {
	if f.left == 0 {
		_ = f.File.Close()
		return f.File.Read(p)
	}
	if len(p) > f.left {
		p = p[:f.left]
	}
	n, err := f.File.Read(p)
	f.left -= n
	return n, err
}
func TestVCFOrderPartialRecordReadFailureIsIncomplete(t *testing.T) {
	path := filepath.Join(realTempDir(t), "partial.vcf")
	writeFile(t, path, []byte("chr1\t12"))
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	problem, _, completed := checkVCFOrderHandleResult(&closeAfterPrefix{f, 7}, 7, false)
	if completed || problem == invalidVCFPosMsg {
		t.Fatalf("partial failed read diagnosed as content: %q completed=%v", problem, completed)
	}
	compressed := gzipVCFBytes(t, []byte("chr1\t12"))
	problem, _, completed = checkVCFOrderHandleResult(bytes.NewReader(compressed[:len(compressed)-8]), int64(len(compressed)), true)
	if !completed || problem != "" {
		t.Fatalf("truncated gzip partial line: %q completed=%v", problem, completed)
	}
}

// Fail the re-read after a successful header inspection.
type closeOnThirdRewind struct {
	*os.File
	rewinds int
}

func (f *closeOnThirdRewind) Seek(offset int64, whence int) (int64, error) {
	if offset == 0 && whence == io.SeekStart {
		f.rewinds++
		if f.rewinds == 3 {
			_ = f.File.Close()
		}
	}
	return f.File.Seek(offset, whence)
}
func TestVCFPlainAndGzipReadFailuresRequestRetry(t *testing.T) {
	for _, compressed := range []bool{false, true} {
		t.Run(map[bool]string{false: "plain", true: "gzip"}[compressed], func(t *testing.T) {
			data := []byte(retryVCFHeader)
			if compressed {
				data = gzipVCFBytes(t, data)
			}
			path := filepath.Join(realTempDir(t), "sample.vcf")
			writeFile(t, path, data)
			f, err := os.Open(path)
			if err != nil {
				t.Fatal(err)
			}
			defer f.Close()
			info := inspectVCF(&closeOnThirdRewind{File: f}, KindVCF, "sample.vcf", int64(len(data)))
			if !info.RetryInspection || info.GzipCopyState == gzipCopyTruncated {
				t.Fatalf("read failure cached as content: %+v", info)
			}
		})
	}
}

func retryFile(t *testing.T, lib *Library, path string) LibraryFile {
	t.Helper()
	files := append([]LibraryFile{}, lib.Unassigned...)
	files = append(files, lib.Unlisted...)
	for _, p := range lib.People {
		files = append(files, p.Files...)
	}
	for _, f := range files {
		if f.ID == PathID(path) {
			return f
		}
	}
	t.Fatalf("file missing: %s", path)
	return LibraryFile{}
}

func TestIncompleteCopyComparisonRescans(t *testing.T) {
	root := realTempDir(t)
	src := filepath.Join(root, "sample.vcf")
	writeFile(t, src, []byte(retryVCFHeader))
	writeFile(t, vcfCopyDestination(src), makeBGZFBlock([]byte(retryVCFHeader), true))
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	useSettledObservationClock(svc)
	calls := 0
	svc.compareVCFCopy = func(ctx context.Context, a, b string, sa, sb FileStamp, custom bool, online func(context.Context, string) (bool, error)) (bool, bool) {
		calls++
		if calls == 1 {
			var cancel context.CancelFunc
			ctx, cancel = context.WithCancel(ctx)
			cancel()
		}
		return compareLocalVCFCopy(ctx, a, b, sa, sb, custom, online)
	}
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	if svc.cache.published == nil || !svc.cache.published.checksIncomplete {
		t.Fatal("incomplete copy snapshot reusable")
	}
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	if calls != 2 {
		t.Fatalf("incomplete copy not retried: calls=%d", calls)
	}
}

func TestFailedSavedReadsRescanWithoutStampChanges(t *testing.T) {
	for _, mode := range []string{"location-fingerprint", "alias-fingerprint", "location-header", "alias-header", "catalog-header"} {
		t.Run(mode, func(t *testing.T) {
			root := realTempDir(t)
			folder := filepath.Join(root, ".hidden")
			if mode == "alias-header" || mode == "alias-fingerprint" {
				folder = realTempDir(t)
			}
			path := filepath.Join(folder, "sample.vcf.gz")
			writeFile(t, path, makeBGZFBlock([]byte(retryVCFHeader), true))
			dir, err := os.Open(folder)
			if err != nil {
				t.Fatal(err)
			}
			fp, _, err := ComputeBrowseFingerprint(dir, filepath.Base(path))
			_ = dir.Close()
			if err != nil {
				t.Fatal(err)
			}
			assignment := RegistryAssignment{Location: path, Person: "person", Name: "Alice", Fingerprint: fp}
			if mode == "alias-header" || mode == "alias-fingerprint" {
				assignment.Root = PathID(folder)
				assignment.Path = "sample.vcf.gz"
			}
			opts := Options{AllowedRoots: []string{root}, BrowseRoots: []string{root, folder}, RegistryPath: filepath.Join(realTempDir(t), "library.json")}
			reg := RegistryFile{Assignments: map[string]RegistryAssignment{PathID(path): assignment}}
			if mode == "catalog-header" {
				opts.MyGenomesRoot = root
				reg.Assignments = nil
				writeFile(t, filepath.Join(root, "Alice", GenomeConfigFileName), []byte("[entry]\nname='Alice'\nkind='genome'\n[[files]]\nrole='vcf'\npath='"+filepath.ToSlash(path)+"'\n"))
			}
			raw, _ := json.Marshal(reg)
			writeFile(t, opts.RegistryPath, raw)
			svc := NewService(opts)
			defer svc.Close()
			useSettledObservationClock(svc)
			calls := 0
			if mode == "location-fingerprint" || mode == "alias-fingerprint" {
				svc.browseFingerprint = func(parent *os.File, name string, buf []byte) (string, FileStamp, error) {
					calls++
					if calls == 1 {
						f, err := os.Open(parent.Name())
						if err != nil {
							t.Fatal(err)
						}
						_ = f.Close()
						return computeBrowseFingerprintWithBuffer(f, name, buf)
					}
					return computeBrowseFingerprintWithBuffer(parent, name, buf)
				}
			} else {
				svc.inspectFile = func(parent *os.File, parentName, name string, meta confined.FileMeta, kind FileKind, needs bool) (inspectedFile, error) {
					calls++
					if calls == 1 {
						f, err := os.Open(parent.Name())
						if err != nil {
							t.Fatal(err)
						}
						_ = f.Close()
						return inspectChildFile(f, parentName, name, meta, kind, needs)
					}
					return inspectChildFile(parent, parentName, name, meta, kind, needs)
				}
			}
			if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
				t.Fatal(err)
			}
			second, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if calls < 2 {
				t.Fatalf("failed saved read reused: calls=%d", calls)
			}
			_ = retryFile(t, second, path)
		})
	}
}

func TestScannedInspectionOpenFailureRetries(t *testing.T) {
	for _, workers := range []int{1, 2} {
		t.Run(fmt.Sprint(workers), func(t *testing.T) {
			root := realTempDir(t)
			bad := filepath.Join(root, "bad.vcf")
			writeFile(t, bad, []byte(retryVCFHeader))
			writeFile(t, filepath.Join(root, "good.vcf"), []byte(retryVCFHeader))
			svc := NewService(Options{AllowedRoots: []string{root}, Workers: workers})
			defer svc.Close()
			useSettledObservationClock(svc)
			calls := 0
			svc.inspectFile = func(parent *os.File, parentName, name string, meta confined.FileMeta, kind FileKind, needs bool) (inspectedFile, error) {
				if name == "bad.vcf" {
					calls++
					if calls == 1 {
						closed, err := os.Open(parent.Name())
						if err != nil {
							t.Fatal(err)
						}
						_ = closed.Close()
						return inspectChildFile(closed, parentName, name, meta, kind, needs)
					}
				}
				return inspectChildFile(parent, parentName, name, meta, kind, needs)
			}
			if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
				t.Fatal(err)
			}
			second, err := svc.Snapshot(context.Background(), SnapshotOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if calls != 2 {
				t.Fatalf("failed scanned open cached as rejected candidate: calls=%d", calls)
			}
			_ = retryFile(t, second, bad)
		})
	}
}

func TestIncompleteInspectionPreservesFileLocationFastPath(t *testing.T) {
	root := realTempDir(t)
	bad := filepath.Join(root, "bad.vcf.gz")
	good := filepath.Join(root, "good.vcf.gz")
	raw := makeBGZFBlock([]byte(retryVCFHeader), true)
	writeFile(t, bad, raw)
	writeFile(t, good, raw)
	svc := NewService(Options{AllowedRoots: []string{root}, Workers: 1})
	defer svc.Close()
	useSettledObservationClock(svc)
	svc.inspectFile = func(parent *os.File, parentName, name string, meta confined.FileMeta, kind FileKind, needs bool) (inspectedFile, error) {
		if name == "bad.vcf.gz" {
			f, err := os.Open(bad)
			if err != nil {
				t.Fatal(err)
			}
			return inspectVCF(closeAtTail{f}, kind, name, meta.Size), nil
		}
		return inspectChildFile(parent, parentName, name, meta, kind, needs)
	}
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{}); err != nil {
		t.Fatal(err)
	}
	scans := 0
	svc.onScanAndBuildStart = func() { scans++ }
	resolved, err := svc.ResolveFileLocation(context.Background(), PathID(good), SnapshotOptions{})
	if err != nil || resolved == nil || scans != 0 {
		t.Fatalf("healthy lookup rescanned incomplete file: scans=%d resolved=%+v err=%v", scans, resolved, err)
	}
}

func TestGzipCopyMidReadFailureIsNotCorruption(t *testing.T) {
	path := filepath.Join(realTempDir(t), "sample.vcf.gz")
	data := gzipVCFBytes(t, []byte(retryVCFHeader))
	writeFile(t, path, data)
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	// gzip.NewReader consumes the ten-byte header successfully. The first read
	// of the compressed body then hits a real closed-descriptor error.
	state, online, completed := checkGzipCopyHandle(&closeAfterPrefix{f, 10}, int64(len(data)))
	if state != gzipCopyUnknown || online || completed {
		t.Fatalf("mid-read failure treated as corruption: state=%v online=%v completed=%v", state, online, completed)
	}
}
