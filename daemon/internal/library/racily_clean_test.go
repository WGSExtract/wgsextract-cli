package library

import (
	"context"
	"path/filepath"
	"runtime"
	"sync/atomic"
	"testing"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const racyTestSecondNs = int64(time.Second)

// racyTestTickNs is an arbitrary whole-second timestamp, as a coarse filesystem records it.
const racyTestTickNs = int64(1_800_000_000) * racyTestSecondNs

func racyTestFineWindowNs() int64 {
	if runtime.GOOS == "windows" {
		return racyFineWindowNsWindows
	}
	return racyFineWindowNs
}

func TestTimestampRacilyCleanWindows(t *testing.T) {
	fine := racyTestFineWindowNs()
	fineTs := racyTestTickNs + 123_456_789
	cases := []struct {
		name       string
		tsNs       int64
		observedNs int64
		want       bool
	}{
		{"coarse stamp observed in its own tick", racyTestTickNs, racyTestTickNs + racyTestSecondNs/2, true},
		{"coarse stamp at observation time", racyTestTickNs, racyTestTickNs, true},
		{"coarse stamp ahead of observation", racyTestTickNs, racyTestTickNs - 1, true},
		{"coarse stamp inside FAT 2 s window", racyTestTickNs, racyTestTickNs + racyCoarseWindowNs - 1, true},
		{"coarse stamp at FAT 2 s window", racyTestTickNs, racyTestTickNs + racyCoarseWindowNs, false},
		{"coarse stamp an hour old", racyTestTickNs, racyTestTickNs + int64(time.Hour), false},
		{"fine stamp inside clock tick", fineTs, fineTs + fine - 1, true},
		{"fine stamp at clock tick", fineTs, fineTs + fine, false},
		{"fine stamp one second old", fineTs, fineTs + racyTestSecondNs, false},
		{"fine stamp ahead of observation", fineTs, fineTs - 1, true},
	}
	for _, tc := range cases {
		if got := timestampRacilyClean(tc.tsNs, tc.observedNs); got != tc.want {
			t.Errorf("%s: timestampRacilyClean(%d, %d) = %v, want %v", tc.name, tc.tsNs, tc.observedNs, got, tc.want)
		}
	}

	observed := racyTestTickNs + int64(time.Hour)
	old := racyTestTickNs
	if stampRacilyClean(FileStamp{MtimeNs: old, CtimeNs: old}, observed) {
		t.Error("stamp with old mtime and ctime must be clean")
	}
	// `cp -p` over an existing file resets mtime; only the new ctime proves the change.
	if !stampRacilyClean(FileStamp{MtimeNs: old, CtimeNs: observed - 1}, observed) {
		t.Error("stamp with a racily clean ctime must be racily clean")
	}
	if !stampRacilyClean(FileStamp{MtimeNs: observed, CtimeNs: old}, observed) {
		t.Error("stamp with a racily clean mtime must be racily clean")
	}
	if stampRacilyClean(FileStamp{MtimeNs: old}, observed) {
		t.Error("missing ctime must not make an old stamp racily clean")
	}
}

func TestScanCachePutsSkipRacilyCleanStamps(t *testing.T) {
	racy := FileStamp{Dev: 1, Ino: 2, Size: 10, MtimeNs: racyTestTickNs, CtimeNs: racyTestTickNs}
	clean := FileStamp{Dev: 1, Ino: 3, Size: 10, MtimeNs: racyTestTickNs, CtimeNs: racyTestTickNs}
	inTick := racyTestTickNs + racyTestSecondNs/2
	settled := racyTestTickNs + racyCoarseWindowNs

	c := newScanCache()
	info := inspectedFile{Kind: KindBAM}
	c.putHeader("/lib/racy.bam", racy, info, inTick)
	c.putHeader("/lib/clean.bam", clean, info, settled)
	if _, ok := c.getHeader("/lib/racy.bam", racy); ok {
		t.Error("header read inside its timestamp tick must not be cached")
	}
	if _, ok := c.getHeader("/lib/clean.bam", clean); !ok {
		t.Error("header read outside its timestamp tick must be cached")
	}
	if st := c.snapshotStats(); st.HeaderCacheMisses != 2 || st.HeaderCacheHits != 1 {
		t.Errorf("header stats = %+v, want 2 misses and 1 hit", st)
	}

	c.putFingerprint("/lib/racy.bam", racy, "fp", inTick)
	c.putFingerprint("/lib/clean.bam", clean, "fp", settled)
	if _, ok := c.getFingerprint("/lib/racy.bam", racy); ok {
		t.Error("racily clean fingerprint must not be cached")
	}
	if _, ok := c.getFingerprint("/lib/clean.bam", clean); !ok {
		t.Error("settled fingerprint must be cached")
	}

	c.putBrowseFP("/lib/racy.bam", racy, "bfp", inTick)
	c.putBrowseFP("/lib/clean.bam", clean, "bfp", settled)
	if _, ok := c.getBrowseFP("/lib/racy.bam", racy); ok {
		t.Error("racily clean browse fingerprint must not be cached")
	}
	if _, ok := c.getBrowseFP("/lib/clean.bam", clean); !ok {
		t.Error("settled browse fingerprint must be cached")
	}

	c.putVCFOrder("/lib/racy.vcf.gz", racy, "", inTick)
	c.putVCFOrder("/lib/clean.vcf.gz", clean, "", settled)
	if _, ok := c.getVCFOrder("/lib/racy.vcf.gz", racy); ok {
		t.Error("racily clean VCF order verdict must not be cached")
	}
	if _, ok := c.getVCFOrder("/lib/clean.vcf.gz", clean); !ok {
		t.Error("settled VCF order verdict must be cached")
	}

	oldStamp := FileStamp{Dev: 1, Ino: 4, Size: 10, MtimeNs: racyTestTickNs - int64(time.Hour), CtimeNs: racyTestTickNs - int64(time.Hour)}
	racyCopy := vcfCopyCacheKey{SourcePath: "/lib/a.vcf", SourceStamp: oldStamp, CopyPath: "/lib/a.vcf.gz", CopyStamp: racy}
	cleanCopy := vcfCopyCacheKey{SourcePath: "/lib/b.vcf", SourceStamp: oldStamp, CopyPath: "/lib/b.vcf.gz", CopyStamp: clean}
	c.putVCFCopy(racyCopy, true, inTick)
	c.putVCFCopy(cleanCopy, true, settled)
	if _, ok := c.getVCFCopy(racyCopy); ok {
		t.Error("VCF copy comparison with a racily clean copy stamp must not be cached")
	}
	if _, ok := c.getVCFCopy(cleanCopy); !ok {
		t.Error("settled VCF copy comparison must be cached")
	}
}

// racyTestDirStamp returns the stamp the scanner records for dir.
func racyTestDirStamp(t *testing.T, dir string) FileStamp {
	t.Helper()
	fd, err := confined.OpenDirNoFollow(dir)
	if err != nil {
		t.Fatalf("open %s: %v", dir, err)
	}
	defer fd.Close()
	meta, err := confined.FileHandleMeta(fd)
	if err != nil {
		t.Fatalf("stat %s: %v", dir, err)
	}
	return stampFromMeta(meta)
}

func racyTestNewestNs(st FileStamp) int64 {
	return max(st.MtimeNs, st.CtimeNs)
}

// newRacyTestLibrary builds person_a/a.bam and person_b/b.bam and returns a service whose
// observation clock reads clock.
func newRacyTestLibrary(t *testing.T, workers int, clock *atomic.Int64) (svc *Service, personA string) {
	t.Helper()
	root := realTempDir(t)
	personA = filepath.Join(root, "person_a")
	writeFile(t, filepath.Join(personA, "a.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))
	writeFile(t, filepath.Join(root, "person_b", "b.bam"), buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:249250621\n"))
	svc = NewService(Options{AllowedRoots: []string{root}, Workers: workers})
	svc.observationClockNs = clock.Load
	t.Cleanup(func() { _ = svc.Close() })
	return svc, personA
}

func racyTestSnapshotFiles(t *testing.T, svc *Service, person string) int {
	t.Helper()
	lib, err := svc.Snapshot(context.Background(), SnapshotOptions{})
	if err != nil {
		t.Fatalf("Snapshot: %v", err)
	}
	return len(findPersonByName(t, lib, person).Files)
}

// A coarse filesystem keeps a directory's stamp when a file is added in the same tick as
// the listing. Rewriting the cached stamps to the post-add stamp reproduces that state on
// any filesystem: the listing claims the current stamp but lacks the new file.
func TestDirCacheRelistsRacilyCleanListingAfterSameTickAdd(t *testing.T) {
	for _, workers := range []int{1, 4} {
		t.Run(map[int]string{1: "sequential", 4: "parallel siblings"}[workers], func(t *testing.T) {
			var clock atomic.Int64
			svc, personA := newRacyTestLibrary(t, workers, &clock)
			// Observe at the directory's own timestamp: the listing shares its tick.
			clock.Store(racyTestNewestNs(racyTestDirStamp(t, personA)))

			if n := racyTestSnapshotFiles(t, svc, "Person A"); n != 1 {
				t.Fatalf("cold scan: Person A files = %d, want 1", n)
			}
			svc.cache.mu.Lock()
			entry := svc.cache.dirs[personA]
			pub := svc.cache.published
			svc.cache.mu.Unlock()
			if entry == nil || pub == nil {
				t.Fatalf("cold scan left no cached listing (%v) or published snapshot (%v)", entry != nil, pub != nil)
			}
			if !entry.RacilyClean || !pub.racilyClean {
				t.Errorf("listing observed in its own tick must be racily clean: entry=%v published=%v", entry.RacilyClean, pub.racilyClean)
			}

			writeFile(t, filepath.Join(personA, "added.vcf.gz"), buildTestBGZF(t, []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")))
			sameTick := racyTestDirStamp(t, personA)
			svc.cache.mu.Lock()
			entry.Stamp = sameTick
			pubDir := pub.dirs[personA]
			pubDir.Stamp = sameTick
			pub.dirs[personA] = pubDir
			before := svc.cache.stats
			svc.cache.mu.Unlock()

			if n := racyTestSnapshotFiles(t, svc, "Person A"); n != 2 {
				t.Fatalf("rescan after same-tick add: Person A files = %d, want 2", n)
			}
			after := svc.Stats()
			if after.SnapshotHits != before.SnapshotHits || after.DirCacheMisses <= before.DirCacheMisses {
				t.Fatalf("racily clean listing was reused: before=%+v after=%+v", before, after)
			}
		})
	}
}

func TestRacilyCleanListingRegainsWarmReuseOutsideWindow(t *testing.T) {
	for _, workers := range []int{1, 4} {
		t.Run(map[int]string{1: "sequential", 4: "parallel siblings"}[workers], func(t *testing.T) {
			var clock atomic.Int64
			svc, personA := newRacyTestLibrary(t, workers, &clock)
			tick := racyTestNewestNs(racyTestDirStamp(t, personA))
			clock.Store(tick)
			if n := racyTestSnapshotFiles(t, svc, "Person A"); n != 1 {
				t.Fatalf("cold scan: Person A files = %d, want 1", n)
			}
			cold := svc.Stats()

			// Later observation, nothing changed: the racily clean parts are read once more.
			clock.Store(tick + int64(time.Hour))
			if n := racyTestSnapshotFiles(t, svc, "Person A"); n != 1 {
				t.Fatalf("settling scan: Person A files = %d, want 1", n)
			}
			settling := svc.Stats()
			if settling.SnapshotHits != cold.SnapshotHits || settling.DirCacheMisses <= cold.DirCacheMisses ||
				settling.HeaderCacheMisses <= cold.HeaderCacheMisses {
				t.Fatalf("racily clean scan must be re-read once: cold=%+v settling=%+v", cold, settling)
			}
			svc.cache.mu.Lock()
			entry := svc.cache.dirs[personA]
			pub := svc.cache.published
			svc.cache.mu.Unlock()
			if entry == nil || pub == nil {
				t.Fatalf("settling scan left no cached listing (%v) or published snapshot (%v)", entry != nil, pub != nil)
			}
			if entry.RacilyClean || pub.racilyClean {
				t.Fatalf("settled listing must be clean: entry=%v published=%v", entry.RacilyClean, pub.racilyClean)
			}

			// Outside the window the settled stamps are trusted again: no directory or header reads.
			clock.Store(tick + int64(time.Hour) + racyTestSecondNs)
			if n := racyTestSnapshotFiles(t, svc, "Person A"); n != 1 {
				t.Fatalf("warm scan: Person A files = %d, want 1", n)
			}
			warm := svc.Stats()
			if warm.SnapshotHits != settling.SnapshotHits+1 || warm.DirCacheMisses != settling.DirCacheMisses ||
				warm.HeaderCacheMisses != settling.HeaderCacheMisses {
				t.Fatalf("settled scan must be reused: settling=%+v warm=%+v", settling, warm)
			}
		})
	}
}

// useSettledObservationClock fixes svc's observation clock one hour after now. Tests that
// assert warm reuse of fixtures they just wrote (including mtimes moved minutes ahead) use
// it so those stamps count as settled rather than racily clean.
func useSettledObservationClock(svc *Service) {
	settledAtNs := time.Now().Add(time.Hour).UnixNano()
	svc.observationClockNs = func() int64 { return settledAtNs }
}

func TestServiceObservationNsDefaultsToWallClock(t *testing.T) {
	svc := NewService(Options{AllowedRoots: []string{t.TempDir()}})
	t.Cleanup(func() { _ = svc.Close() })
	if svc.observationClockNs != nil {
		t.Fatal("NewService must leave the observation clock unset so scans use the wall clock")
	}
	before := time.Now().UnixNano()
	got := svc.observationNs()
	after := time.Now().UnixNano()
	if got < before || got > after {
		t.Fatalf("observationNs() = %d, want wall clock within [%d, %d]", got, before, after)
	}
}
