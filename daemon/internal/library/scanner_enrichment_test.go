package library

import (
	"context"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// TestSnapshotCoalescingDoesNotDropSexEnrichment proves that an in-flight scan
// lacking SexLookup (even when CoverageLookup and LineageLookup match) MUST NOT
// coalesce with a concurrent Snapshot call that requests SexLookup.
func TestSnapshotCoalescingDoesNotDropSexEnrichment(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	svc := NewService(Options{AllowedRoots: []string{root}})
	defer func() { _ = svc.Close() }()

	scanStarted := make(chan struct{})
	releaseScan := make(chan struct{})
	followerDecision := make(chan string, 1)
	var pauseOnce sync.Once

	svc.onScanAndBuildStart = func() {
		pauseOnce.Do(func() {
			close(scanStarted)
			<-releaseScan
		})
	}
	svc.onSingleflightJoin = func() {
		select {
		case followerDecision <- "joined":
		default:
		}
	}
	svc.onSingleflightWait = func() {
		select {
		case followerDecision <- "waited":
		default:
		}
	}
	defer func() {
		svc.onScanAndBuildStart = nil
		svc.onSingleflightJoin = nil
		svc.onSingleflightWait = nil
	}()

	covLookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*CoverageSummary {
		out := make(map[string]*CoverageSummary, len(targets))
		for _, tgt := range targets {
			d := 28.0
			out[tgt.FileID] = &CoverageSummary{
				JobID:       "cov-1",
				Scope:       "whole_file",
				MeanDepth:   &d,
				DepthMethod: "read_counts",
			}
		}
		return out
	}
	lineageLookup := func(_ context.Context) []LineageResult { return nil }

	var sexLookupCalls atomic.Int32
	sexLookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
		sexLookupCalls.Add(1)
		out := make(map[string]*LibrarySex, len(targets))
		for _, tgt := range targets {
			out[tgt.FileID] = &LibrarySex{
				Value:      "Female",
				Method:     "chrX/chrY depth",
				Confidence: "high",
				Declared:   false,
			}
		}
		return out
	}

	type snapResult struct {
		lib *Library
		err error
	}
	ctx, cancel := context.WithCancel(context.Background())
	var scans sync.WaitGroup
	release := sync.OnceFunc(func() { close(releaseScan) })
	defer func() { cancel(); release(); scans.Wait() }()
	leaderDone := make(chan snapResult, 1)
	followerDone := make(chan snapResult, 1)

	scans.Add(1)
	// Leader scans with coverage + lineage, intentionally omitting SexLookup.
	go func() {
		defer scans.Done()
		lib, err := svc.Snapshot(ctx, SnapshotOptions{
			IncludeUnlisted: true,
			CoverageLookup:  covLookup,
			LineageLookup:   lineageLookup,
		})
		leaderDone <- snapResult{lib: lib, err: err}
	}()

	select {
	case <-scanStarted:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for scan start")
	}

	scans.Add(1)
	// Concurrent follower requests coverage + lineage + sex while leader is in-flight.
	go func() {
		defer scans.Done()
		lib, err := svc.Snapshot(ctx, SnapshotOptions{
			IncludeUnlisted: true,
			CoverageLookup:  covLookup,
			SexLookup:       sexLookup,
			LineageLookup:   lineageLookup,
		})
		followerDone <- snapResult{lib: lib, err: err}
	}()

	// Wait deterministically until the follower reaches Snapshot in-flight
	// coalescing: if the bug is present it triggers onSingleflightJoin; when
	// fixed it rejects coalescing and triggers onSingleflightWait.
	var decision string
	select {
	case decision = <-followerDecision:
	case <-time.After(2 * time.Second):
		release()
		t.Fatal("timed out waiting for follower to reach in-flight coalescing")
	}
	release()

	leaderRes := <-leaderDone
	followerRes := <-followerDone
	if leaderRes.err != nil {
		t.Fatalf("leader Snapshot failed: %v", leaderRes.err)
	}
	if followerRes.err != nil {
		t.Fatalf("follower Snapshot failed: %v", followerRes.err)
	}
	if decision != "waited" {
		t.Fatalf("expected follower requesting SexLookup to wait for unenriched leader, got %q", decision)
	}

	if sexLookupCalls.Load() == 0 {
		t.Fatalf("follower requesting SexLookup coalesced onto unenriched leader (sexLookupCalls=0, CoalescedScans=%d)", svc.Stats().CoalescedScans)
	}
	if len(followerRes.lib.People) != 1 || len(followerRes.lib.People[0].Files) != 1 {
		t.Fatalf("unexpected follower people: %+v", followerRes.lib.People)
	}
	person := followerRes.lib.People[0]
	file := person.Files[0]
	if file.ObservedSex == nil || file.ObservedSex.Value != "Female" {
		t.Fatalf("expected follower file ObservedSex=Female, got %+v", file.ObservedSex)
	}
	if person.SexEvidence == nil || person.SexEvidence.Value != "Female" {
		t.Fatalf("expected follower person SexEvidence=Female, got %+v", person.SexEvidence)
	}
	if got := svc.Stats().CoalescedScans; got != 0 {
		t.Fatalf("expected CoalescedScans == 0 when follower requires sex enrichment, got %d", got)
	}
}

// TestSnapshotCacheFastPathDoesNotDropLineageEnrichment proves that a cached
// snapshot built with CoverageLookup + SexLookup (but without LineageLookup)
// MUST NOT be returned on the cache fast-path to a caller requesting LineageLookup.
func TestSnapshotCacheFastPathDoesNotDropLineageEnrichment(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	srcVCF := filepath.Join(aliceDir, "alice.vcf")
	outVCF := filepath.Join(aliceDir, "alice.sorted.vcf")
	vcfBody := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	writeFile(t, srcVCF, vcfBody)
	writeFile(t, outVCF, vcfBody)

	svc := NewService(Options{AllowedRoots: []string{root}})
	useSettledObservationClock(svc)
	defer func() { _ = svc.Close() }()

	covLookup := func(_ context.Context, _ []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*CoverageSummary {
		return nil
	}
	sexLookup := func(_ context.Context, _ []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
		return nil
	}
	var lineageCalls atomic.Int32
	lineageLookup := func(_ context.Context) []LineageResult {
		lineageCalls.Add(1)
		return []LineageResult{
			{
				JobID:           "job-sort-1",
				Op:              "vcf/sort",
				Finished:        "2026-12-01T12:00:00Z",
				OutputPath:      outVCF,
				SourcePaths:     []string{srcVCF},
				CompleteSources: true,
			},
		}
	}

	// Step 1: Populate cache with coverage + sex, omitting LineageLookup.
	snap1, err := svc.Snapshot(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  covLookup,
		SexLookup:       sexLookup,
	})
	if err != nil {
		t.Fatalf("first Snapshot failed: %v", err)
	}
	if len(snap1.People) != 1 || len(snap1.People[0].Files) != 2 {
		t.Fatalf("expected 1 person with 2 VCF files, got %+v", snap1.People)
	}

	// Step 2: Request lineage on the unchanged tree -> MUST NOT hit the unenriched cache!
	snap2, err := svc.Snapshot(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  covLookup,
		SexLookup:       sexLookup,
		LineageLookup:   lineageLookup,
	})
	if err != nil {
		t.Fatalf("lineage Snapshot failed: %v", err)
	}
	if lineageCalls.Load() != 1 {
		t.Fatalf("expected LineageLookup to run once, got %d calls (SnapshotHits=%d)", lineageCalls.Load(), svc.Stats().SnapshotHits)
	}

	byName := make(map[string]LibraryFile, 2)
	for _, f := range snap2.People[0].Files {
		byName[f.Name] = f
	}
	srcFile, okSrc := byName["alice.vcf"]
	outFile, okOut := byName["alice.sorted.vcf"]
	if !okSrc || !okOut {
		t.Fatalf("missing expected VCF files in snap2: %+v", snap2.People[0].Files)
	}
	if outFile.Job != "job-sort-1" || !outFile.SourcesComplete || len(outFile.SourceIDs) != 1 || outFile.SourceIDs[0] != srcFile.ID {
		t.Fatalf("expected sorted VCF to carry lineage from alice.vcf (%s), got job=%q complete=%v sources=%v",
			srcFile.ID, outFile.Job, outFile.SourcesComplete, outFile.SourceIDs)
	}
	if len(srcFile.ResultIDs) != 1 || srcFile.ResultIDs[0] != outFile.ID {
		t.Fatalf("expected source VCF to link to sorted VCF (%s), got results=%v", outFile.ID, srcFile.ResultIDs)
	}

	// Step 3: Repeating the same lineage-enriched request hits the cache without re-running LineageLookup.
	hitsBefore := svc.Stats().SnapshotHits
	snap3, err := svc.Snapshot(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		CoverageLookup:  covLookup,
		SexLookup:       sexLookup,
		LineageLookup:   lineageLookup,
	})
	if err != nil {
		t.Fatalf("cached lineage Snapshot failed: %v", err)
	}
	if svc.Stats().SnapshotHits != hitsBefore+1 {
		t.Fatalf("expected cache hit on repeated lineage request, hits=%d -> %d", hitsBefore, svc.Stats().SnapshotHits)
	}
	if lineageCalls.Load() != 1 {
		t.Fatalf("expected LineageLookup not to re-run on cache hit, got %d calls", lineageCalls.Load())
	}
	for _, f := range snap3.People[0].Files {
		if f.Name == "alice.sorted.vcf" && f.Job != "job-sort-1" {
			t.Fatalf("cached snapshot lost lineage job ID: %+v", f)
		}
	}

	// Step 4: A less-enriched request (no lookups) can still reuse the superset cached snapshot.
	hitsBefore = svc.Stats().SnapshotHits
	if _, err := svc.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("subset Snapshot failed: %v", err)
	}
	if svc.Stats().SnapshotHits != hitsBefore+1 {
		t.Fatalf("expected cache hit when cached snapshot is a superset of requested enrichments, hits=%d -> %d", hitsBefore, svc.Stats().SnapshotHits)
	}
}

// TestSnapshotCoalescingSupersetLeaderSatisfiesLessEnrichedFollower proves that
// a more-enriched in-flight leader can safely satisfy a concurrent less-enriched
// follower while never coalescing in the opposite (under-enriched) direction.
func TestSnapshotCoalescingSupersetLeaderSatisfiesLessEnrichedFollower(t *testing.T) {
	root := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	bamPath := filepath.Join(aliceDir, "alice.bam")
	writeFile(t, bamPath, buildTestBAM(t, "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:248956422\n"))

	svc := NewService(Options{AllowedRoots: []string{root}})
	defer func() { _ = svc.Close() }()

	scanStarted := make(chan struct{})
	releaseScan := make(chan struct{})
	followerJoined := make(chan struct{}, 1)
	var pauseOnce sync.Once

	svc.onScanAndBuildStart = func() {
		pauseOnce.Do(func() {
			close(scanStarted)
			<-releaseScan
		})
	}
	svc.onSingleflightJoin = func() {
		select {
		case followerJoined <- struct{}{}:
		default:
		}
	}
	defer func() {
		svc.onScanAndBuildStart = nil
		svc.onSingleflightJoin = nil
	}()

	covLookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*CoverageSummary {
		out := make(map[string]*CoverageSummary, len(targets))
		for _, tgt := range targets {
			d := 31.0
			out[tgt.FileID] = &CoverageSummary{JobID: "cov-superset", Scope: "whole_file", MeanDepth: &d}
		}
		return out
	}
	sexLookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
		out := make(map[string]*LibrarySex, len(targets))
		for _, tgt := range targets {
			out[tgt.FileID] = &LibrarySex{Value: "Male", Method: "chrX/chrY depth", Confidence: "high"}
		}
		return out
	}
	lineageLookup := func(_ context.Context) []LineageResult { return nil }

	type snapResult struct {
		lib *Library
		err error
	}
	leaderDone := make(chan snapResult, 1)
	followerDone := make(chan snapResult, 1)

	// Leader runs WITH coverage + sex + lineage enrichment.
	go func() {
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{
			IncludeUnlisted: true,
			CoverageLookup:  covLookup,
			SexLookup:       sexLookup,
			LineageLookup:   lineageLookup,
		})
		leaderDone <- snapResult{lib: lib, err: err}
	}()

	<-scanStarted

	// Follower runs WITHOUT enrichments -> may safely coalesce onto the superset leader.
	go func() {
		lib, err := svc.Snapshot(context.Background(), SnapshotOptions{
			IncludeUnlisted: true,
		})
		followerDone <- snapResult{lib: lib, err: err}
	}()

	select {
	case <-followerJoined:
	case <-time.After(2 * time.Second):
		close(releaseScan)
		t.Fatal("timed out waiting for less-enriched follower to join superset leader")
	}
	close(releaseScan)

	leaderRes := <-leaderDone
	followerRes := <-followerDone
	if leaderRes.err != nil || followerRes.err != nil {
		t.Fatalf("unexpected errors: leader=%v follower=%v", leaderRes.err, followerRes.err)
	}
	if leaderRes.lib.People[0].Files[0].ObservedSex == nil || leaderRes.lib.People[0].Files[0].ObservedSex.Value != "Male" {
		t.Fatalf("expected leader ObservedSex=Male, got %+v", leaderRes.lib.People[0].Files[0].ObservedSex)
	}
	if got := svc.Stats().CoalescedScans; got != 1 {
		t.Fatalf("expected CoalescedScans == 1 for superset leader + subset follower, got %d", got)
	}
}

// TestSnapshotWithStaleRejectsUnderEnrichedMemoryAndDiskCache proves that neither
// an in-memory cached snapshot nor a disk-warmed snapshot lacking requested
// enrichment (sex or lineage) is returned by SnapshotWithStale.
func TestSnapshotWithStaleRejectsUnderEnrichedMemoryAndDiskCache(t *testing.T) {
	root := realTempDir(t)
	cacheDir := realTempDir(t)
	aliceDir := filepath.Join(root, "Alice")
	srcVCF := filepath.Join(aliceDir, "alice.vcf")
	outVCF := filepath.Join(aliceDir, "alice.sorted.vcf")
	vcfBody := []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
	writeFile(t, srcVCF, vcfBody)
	writeFile(t, outVCF, vcfBody)

	sexLookup := func(_ context.Context, targets []CoverageFileTarget, _ func(string, FileStamp) string) map[string]*LibrarySex {
		out := make(map[string]*LibrarySex, len(targets))
		for _, tgt := range targets {
			if filepath.Base(tgt.Path) == "alice.vcf" {
				out[tgt.FileID] = &LibrarySex{Value: "Female", Method: "chrX/chrY depth", Confidence: "high"}
			}
		}
		return out
	}
	lineageLookup := func(_ context.Context) []LineageResult {
		return []LineageResult{
			{
				JobID:           "job-sort-stale",
				Op:              "vcf/sort",
				Finished:        "2026-12-01T12:00:00Z",
				OutputPath:      outVCF,
				SourcePaths:     []string{srcVCF},
				CompleteSources: true,
			},
		}
	}

	opts := Options{
		AllowedRoots: []string{root},
		CacheDir:     cacheDir,
	}

	// 1. Populate in-memory & disk cache WITHOUT sex or lineage enrichment.
	svc1 := NewService(opts)
	if _, err := svc1.Snapshot(context.Background(), SnapshotOptions{IncludeUnlisted: true}); err != nil {
		t.Fatalf("svc1 Snapshot: %v", err)
	}

	// In-memory SnapshotWithStale requesting lineage MUST NOT serve the unenriched snapshot.
	snapMem, isStaleMem, err := svc1.SnapshotWithStale(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		LineageLookup:   lineageLookup,
	}, true)
	if err != nil {
		t.Fatalf("svc1 SnapshotWithStale(lineage): %v", err)
	}
	if isStaleMem {
		t.Fatal("expected stale=false when in-memory snapshot lacks requested lineage enrichment")
	}
	foundLineage := false
	for _, f := range snapMem.People[0].Files {
		if f.Name == "alice.sorted.vcf" && f.Job == "job-sort-stale" {
			foundLineage = true
		}
	}
	if !foundLineage {
		t.Fatalf("expected fresh lineage enrichment in snapMem, got %+v", snapMem.People[0].Files)
	}
	if err := svc1.Close(); err != nil {
		t.Fatalf("svc1 Close: %v", err)
	}

	// 2. Restart from disk cache (warm snapshot has lineage ONLY, no sex).
	// Requesting sex + lineage via SnapshotWithStale MUST NOT serve the warm snapshot lacking sex.
	svc2 := NewService(opts)
	snapWarmMiss, isStaleWarmMiss, err := svc2.SnapshotWithStale(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		SexLookup:       sexLookup,
		LineageLookup:   lineageLookup,
	}, true)
	if err != nil {
		t.Fatalf("svc2 SnapshotWithStale(sex+lineage): %v", err)
	}
	if isStaleWarmMiss {
		t.Fatal("expected stale=false when disk-warmed snapshot lacks requested sex enrichment")
	}
	if snapWarmMiss.People[0].SexEvidence == nil || snapWarmMiss.People[0].SexEvidence.Value != "Female" {
		t.Fatalf("expected fresh sex enrichment in snapWarmMiss, got %+v", snapWarmMiss.People[0].SexEvidence)
	}
	if err := svc2.Close(); err != nil {
		t.Fatalf("svc2 Close: %v", err)
	}

	// 3. Restart again: disk cache now carries BOTH sex + lineage -> SnapshotWithStale hits warm cache!
	svc3 := NewService(opts)
	defer func() { _ = svc3.Close() }()
	snapWarmHit, isStaleWarmHit, err := svc3.SnapshotWithStale(context.Background(), SnapshotOptions{
		IncludeUnlisted: true,
		SexLookup:       sexLookup,
		LineageLookup:   lineageLookup,
	}, true)
	if err != nil {
		t.Fatalf("svc3 SnapshotWithStale(sex+lineage): %v", err)
	}
	if !isStaleWarmHit {
		t.Fatal("expected stale=true when disk-warmed snapshot satisfies requested sex+lineage enrichment")
	}
	if snapWarmHit.People[0].SexEvidence == nil || snapWarmHit.People[0].SexEvidence.Value != "Female" {
		t.Fatalf("expected preserved sex enrichment in warm hit, got %+v", snapWarmHit.People[0].SexEvidence)
	}
	foundWarmLineage := false
	for _, f := range snapWarmHit.People[0].Files {
		if f.Name == "alice.sorted.vcf" && f.Job == "job-sort-stale" {
			foundWarmLineage = true
		}
	}
	if !foundWarmLineage {
		t.Fatalf("expected preserved lineage enrichment in warm hit, got %+v", snapWarmHit.People[0].Files)
	}
}
