package library

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	readDirBatchSize          = 256
	vcfCopyMaxBytes           = 16 << 20
	vcfCopyMaxCompressedBytes = vcfCopyMaxBytes + (vcfCopyMaxBytes >> 6) + (64 << 10)
	vcfCopyCompareChunk       = 256 << 10
)

// Options configures a native Go library Scanner/Service.
type Options struct {
	// WorkspaceDir identifies the existing workspace for an uncreated My Genomes root.
	WorkspaceDir string
	// AllowedRoots specifies the host root directories allowed to be scanned.
	AllowedRoots []string
	// BrowseRoots optionally restricts /v1/browse and genome selection independently of AllowedRoots.
	// When nil, Browse falls back to AllowedRoots; a non-nil empty slice denies all browse roots.
	BrowseRoots []string
	// MyGenomesRoot optionally specifies the My Genomes root directory.
	MyGenomesRoot string
	// RegistryPath optionally points to library.json for read-only overlay of edits/visibility/origins.
	RegistryPath string
	// CacheDir optionally points to the daemon's local SSD state directory for persisting
	// library-scan-cache.v1.json (headers, wgse-fp1 fingerprints, VCF checks, and warm snapshot).
	// When empty (or inside any allowed/browse/My Genomes root), no disk cache file is read or written.
	CacheDir string
	// ReferenceRoots lists configured reference library directories to skip.
	ReferenceRoots []string
	// MaxDepth bounds subdirectory recursion (default MaxDepth = 8).
	MaxDepth int
	// MaxEntries bounds total directory entries examined (default MaxEntries = 20_000).
	MaxEntries int
	// MaxFiles bounds total genomic files indexed (default MaxFiles = 2_000).
	MaxFiles int
	// Workers bounds concurrent header inspection goroutines per directory (default min(GOMAXPROCS, 8)).
	Workers int
	// AllowedRootsAccessOnly limits automatic library discovery to MyGenomesRoot
	// while keeping AllowedRoots active for file access, browsing, and viewing.
	AllowedRootsAccessOnly bool
	// AllowDestructive permits confirmed deletion of verified generated output files.
	AllowDestructive bool
	// IsOnlineOnlyPath optionally overrides platform cloud-offline detection (useful in tests).
	IsOnlineOnlyPath func(context.Context, string) (bool, error)
	// ClassifyStoragePath optionally overrides platform storage-locality classification
	// (returning "", "cloud", or "network"; useful in tests).
	ClassifyStoragePath func(context.Context, string) (string, error)
}

// CoverageLookupFunc resolves saved whole-file coverage summaries for visible
// local BAM/CRAM targets. The fingerprint callback lazily computes and caches a
// confined wgse-fp1 content fingerprint without materializing cloud files.
type CoverageLookupFunc func(
	ctx context.Context,
	targets []CoverageFileTarget,
	fingerprint func(path string, stamp FileStamp) string,
) map[string]*CoverageSummary

// SexLookupFunc resolves saved verified observed-sex evidence (from library/facts/detect-sex
// or detailed microarray/identify jobs) for visible local files lacking observed sex.
type SexLookupFunc func(
	ctx context.Context,
	targets []CoverageFileTarget,
	fingerprint func(path string, stamp FileStamp) string,
) map[string]*LibrarySex

// LineageResult describes one succeeded job's artifact-to-source relationship for library files.
type LineageResult struct {
	JobID           string
	Op              string
	Finished        string
	FinishedNs      int64
	FinishedSeq     uint64
	OutputPath      string
	OutputSize      *int64
	SourcePaths     []string
	CompleteSources bool
	// Only a single recorded input can establish a sorted VCF's identity.
	SortInputFingerprint  string
	SortOutputFingerprint string
}

// LineageLookupFunc returns succeeded job lineage results used to link outputs to sources.
type LineageLookupFunc func(ctx context.Context) []LineageResult

// SnapshotOptions selects projection, redaction, and invalidation inputs for a Snapshot call.
type SnapshotOptions struct {
	// IncludeUnlisted includes unlisted files and absolute desktop locations/generations/selections.
	// Ignored whenever RedactRemote is true.
	IncludeUnlisted bool
	// RedactRemote strips ALL raw host filesystem paths, folder roots, selections, prose notes, and unlisted items.
	RedactRemote bool
	// JobEpoch tracks the native JobManager completion generation so job finishes invalidate immediately.
	JobEpoch uint64
	// CoverageLookup optionally attaches verified saved coverage job summaries to visible BAM/CRAM files.
	CoverageLookup CoverageLookupFunc
	// SexLookup optionally attaches verified saved observed-sex job receipts to visible local files.
	SexLookup SexLookupFunc
	// LineageLookup optionally links succeeded job outputs to their source library files.
	LineageLookup LineageLookupFunc
}

// scanEnrichmentMask identifies which optional enrichment passes were requested
// for or applied to a Library snapshot.
type scanEnrichmentMask uint8

const (
	enrichmentCoverage scanEnrichmentMask = 1 << iota
	enrichmentSex
	enrichmentLineage
	enrichmentMaskAll = enrichmentCoverage | enrichmentSex | enrichmentLineage
)

func (o SnapshotOptions) enrichmentMask() scanEnrichmentMask {
	var mask scanEnrichmentMask
	if o.CoverageLookup != nil {
		mask |= enrichmentCoverage
	}
	if o.SexLookup != nil {
		mask |= enrichmentSex
	}
	if o.LineageLookup != nil {
		mask |= enrichmentLineage
	}
	return mask
}

// satisfies reports whether a snapshot built with m contains every enrichment pass required by want.
func (m scanEnrichmentMask) satisfies(want scanEnrichmentMask) bool {
	return m&want == want
}

type inflightScanKey struct {
	gen        uint64
	jobEpoch   uint64
	enrichment scanEnrichmentMask
}

func (k inflightScanKey) satisfies(want inflightScanKey) bool {
	return k.gen == want.gen &&
		k.jobEpoch == want.jobEpoch &&
		k.enrichment.satisfies(want.enrichment)
}

func (s *Service) newInflightScanKey(snapOpts SnapshotOptions) inflightScanKey {
	return inflightScanKey{
		gen:        s.cache.currentGen(),
		jobEpoch:   snapOpts.JobEpoch,
		enrichment: snapOpts.enrichmentMask(),
	}
}

type inflightScan struct {
	key          inflightScanKey
	done         chan struct{}
	full         *Library
	desktopSnap  *Library
	locs         map[string]string
	stamps       map[string]FileStamp
	normRoots    []string
	opts         Options
	startGen     uint64
	regStatus    RegistryReadStatus
	isOnlineOnly func(context.Context, string) (bool, error)
	err          error
}

// Service provides confined, cloud-safe, stat-cached library scanning and My Genomes grouping.
type Service struct {
	// Lock hierarchy (strictly ordered to prevent deadlocks):
	// policyMu -> scanMu -> diskWriteMu -> cfgMu -> cache.mu.
	// inflightMu and flushTimerMu are strict leaf locks (never acquire another lock while held).
	// Policy publishers (SetAllowedRoots, SetAllowDestructive) take policyMu.Lock(),
	// while mutations take policyMu.RLock() from admission through commit.
	policyMu sync.RWMutex
	cfgMu    sync.RWMutex
	opts     Options
	scanMu   sync.Mutex
	cache    *scanCache

	readDir              func(*os.File, int) ([]os.DirEntry, error)
	readDirNames         func(*os.File, int) ([]string, error)
	openChildDir         func(*os.File, string) (*os.File, error)
	unlinkPhoto          func(*os.File, string) error
	unlinkOutput         func(VerifiedFile, []string, *FileStamp) error
	overlapLookupWarning sync.Once

	inflightMu sync.Mutex
	inflight   *inflightScan
	bgClosed   bool

	bgCtx          context.Context
	bgCancel       context.CancelFunc
	bgWG           sync.WaitGroup
	ownershipProbe chan struct{}

	diskWriteMu  sync.Mutex
	flushTimerMu sync.Mutex
	flushTimer   *time.Timer
	flushClosed  bool
	flushWG      sync.WaitGroup

	// observationClockNs overrides the wall clock used by the racily-clean rule (cache.go).
	// Nil in production; tests set a fixed clock to model fresh or settled stamps.
	observationClockNs func() int64

	inspectFile       func(*os.File, string, string, confined.FileMeta, FileKind, bool) (inspectedFile, error)
	checkVCFOrder     func(string, FileStamp, bool) (string, bool)
	compareVCFCopy    func(context.Context, string, string, FileStamp, FileStamp, bool, func(context.Context, string) (bool, error)) (bool, bool)
	browseFingerprint func(*os.File, string, []byte) (string, FileStamp, error)

	// Optional white-box test hooks (nil in production).
	onBeforePolicyLock   func(op string)
	onPolicyLockAcquired func(op string)
	onScanAndBuildStart  func()
	onSingleflightJoin   func()
	onSingleflightWait   func()
}

// NewService constructs a native Go library scanning service.
func NewService(opts Options) *Service {
	if opts.MaxDepth <= 0 {
		opts.MaxDepth = MaxDepth
	}
	if opts.MaxEntries <= 0 {
		opts.MaxEntries = MaxEntries
	}
	if opts.MaxFiles <= 0 {
		opts.MaxFiles = MaxFiles
	}
	if opts.Workers <= 0 {
		w := runtime.GOMAXPROCS(0)
		if w > 8 {
			w = 8
		}
		if w < 1 {
			w = 1
		}
		opts.Workers = w
	}
	opts.AllowedRoots = append([]string(nil), opts.AllowedRoots...)
	if opts.BrowseRoots != nil {
		cp := make([]string, len(opts.BrowseRoots))
		copy(cp, opts.BrowseRoots)
		opts.BrowseRoots = cp
	}
	opts.ReferenceRoots = append([]string(nil), opts.ReferenceRoots...)
	bgCtx, bgCancel := context.WithCancel(context.Background())
	svc := &Service{
		opts:        opts,
		inspectFile: inspectChildFile, checkVCFOrder: checkVCFOrderOnDisk, compareVCFCopy: compareLocalVCFCopy, browseFingerprint: computeBrowseFingerprintWithBuffer,
		cache:          newScanCache(),
		readDir:        (*os.File).ReadDir,
		readDirNames:   (*os.File).Readdirnames,
		openChildDir:   confined.OpenChildDirNoFollow,
		unlinkPhoto:    confined.UnlinkChildNoFollow,
		unlinkOutput:   UnlinkVerifiedFile,
		bgCtx:          bgCtx,
		bgCancel:       bgCancel,
		ownershipProbe: make(chan struct{}, 1),
	}
	if strings.TrimSpace(opts.CacheDir) != "" {
		svc.cache.onDirty = svc.scheduleDiskFlush
		if cacheDir, protected, ok, _ := svc.cacheDirConfig(); ok {
			if payload := svc.loadDiskCache(cacheDir, protected); payload != nil {
				svc.applyDiskCachePayload(payload)
			}
		}
	}
	if opts.MyGenomesRoot != "" && opts.RegistryPath != "" && !svc.StateDirInAllowedRoots() {
		isOnlineOnly := opts.IsOnlineOnlyPath
		if isOnlineOnly == nil {
			isOnlineOnly = dataless.IsOnlineOnlyPath
		}
		migrateLegacyRegistryToMyGenomes(context.Background(), opts.MyGenomesRoot, opts.RegistryPath, isOnlineOnly)
	}
	return svc
}

// observationNs returns a time no later than any filesystem read that follows the call.
func (s *Service) observationNs() int64 {
	if s.observationClockNs != nil {
		return s.observationClockNs()
	}
	return time.Now().UnixNano()
}

// Close cancels background revalidation, stops the async cache flush timer, and flushes
// any pending SSD scan cache updates synchronously. Safe to call multiple times.
func (s *Service) Close() error {
	if s == nil {
		return nil
	}
	s.inflightMu.Lock()
	s.bgClosed = true
	s.inflightMu.Unlock()

	s.bgCancel()
	s.bgWG.Wait()

	s.flushTimerMu.Lock()
	s.flushClosed = true
	if s.flushTimer != nil {
		s.flushTimer.Stop()
	}
	s.flushTimerMu.Unlock()

	s.flushWG.Wait()
	return s.flushDiskCacheSync()
}

// SetAllowedRootsAccessOnly toggles whether AllowedRoots are used for access only
// (without automatically scanning them into the library) and invalidates the cache.
func (s *Service) SetAllowedRootsAccessOnly(accessOnly bool) {
	s.policyMu.Lock()
	defer s.policyMu.Unlock()
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()

	s.cfgMu.Lock()
	changed := s.opts.AllowedRootsAccessOnly != accessOnly
	s.opts.AllowedRootsAccessOnly = accessOnly
	s.cfgMu.Unlock()

	if changed {
		s.cache.invalidate()
		if err := s.flushDiskCacheLocked(true); err != nil {
			_ = s.unlinkStaleDiskCacheLocked()
			s.cache.mu.Lock()
			s.cache.markDirtyLocked()
			s.cache.mu.Unlock()
		}
	}
}

// SetAllowedRoots replaces the configured allowed roots and immediately invalidates the cache.
// Serializes against in-flight mutations via policyMu and against disk-cache flushes via diskWriteMu
// so root revocation cannot complete while a mutation or cache write operates on prior roots.
func (s *Service) SetAllowedRoots(roots []string) {
	if s.onBeforePolicyLock != nil {
		s.onBeforePolicyLock("roots")
	}
	s.policyMu.Lock()
	defer s.policyMu.Unlock()
	if s.onPolicyLockAcquired != nil {
		s.onPolicyLockAcquired("roots")
	}
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()
	s.cfgMu.Lock()
	s.opts.AllowedRoots = append([]string(nil), roots...)
	s.cfgMu.Unlock()
	s.cache.invalidate()
	if err := s.flushDiskCacheLocked(true); err != nil {
		_ = s.unlinkStaleDiskCacheLocked()
		s.cache.mu.Lock()
		s.cache.markDirtyLocked()
		s.cache.mu.Unlock()
	}
}

// AllowedRoots returns a copy of the configured allowed roots.
func (s *Service) AllowedRoots() []string {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	return append([]string(nil), s.opts.AllowedRoots...)
}

// AllowDestructive reports whether confirmed generated output deletion is enabled.
func (s *Service) AllowDestructive() bool {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	return s.opts.AllowDestructive
}

// SetAllowDestructive updates whether confirmed generated output deletion is permitted.
// Serializes against in-flight destructive mutations via policyMu.
func (s *Service) SetAllowDestructive(allowed bool) {
	if s.onBeforePolicyLock != nil {
		s.onBeforePolicyLock("destructive")
	}
	s.policyMu.Lock()
	defer s.policyMu.Unlock()
	if s.onPolicyLockAcquired != nil {
		s.onPolicyLockAcquired("destructive")
	}
	s.cfgMu.Lock()
	s.opts.AllowDestructive = allowed
	s.cfgMu.Unlock()
}

// RegistryPath returns the configured library.json path (may be empty).
func (s *Service) RegistryPath() string {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	return s.opts.RegistryPath
}

// MyGenomesRoot returns the configured My Genomes root directory (may be empty).
func (s *Service) MyGenomesRoot() string {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	return s.opts.MyGenomesRoot
}

func relocateLibraryPrefix(p, oldRoot, newRoot string) string {
	if p == "" || oldRoot == "" || newRoot == "" {
		return p
	}
	cleanP := filepath.Clean(p)
	cleanOld := filepath.Clean(oldRoot)
	cleanNew := filepath.Clean(newRoot)
	if cleanP == cleanOld {
		return cleanNew
	}
	rel, err := filepath.Rel(cleanOld, cleanP)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return p
	}
	return filepath.Join(cleanNew, rel)
}

// RelocateOptions returns a copy of this Service's Options with paths inside
// oldRoot rewritten to newRoot. Serialized against disk cache flushes via diskWriteMu.
func (s *Service) RelocateOptions(oldRoot, newRoot string) Options {
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	opts := s.opts
	opts.RegistryPath = relocateLibraryPrefix(opts.RegistryPath, oldRoot, newRoot)
	opts.CacheDir = relocateLibraryPrefix(opts.CacheDir, oldRoot, newRoot)
	opts.MyGenomesRoot = relocateLibraryPrefix(opts.MyGenomesRoot, oldRoot, newRoot)
	opts.WorkspaceDir = relocateLibraryPrefix(opts.WorkspaceDir, oldRoot, newRoot)
	if opts.AllowedRoots != nil {
		relocated := make([]string, len(opts.AllowedRoots))
		for i, r := range opts.AllowedRoots {
			relocated[i] = relocateLibraryPrefix(r, oldRoot, newRoot)
		}
		opts.AllowedRoots = relocated
	}
	if opts.BrowseRoots != nil {
		relocated := make([]string, len(opts.BrowseRoots))
		for i, r := range opts.BrowseRoots {
			relocated[i] = relocateLibraryPrefix(r, oldRoot, newRoot)
		}
		opts.BrowseRoots = relocated
	}
	return opts
}

// StateDirInAllowedRoots reports whether the library.json parent directory falls inside
// any configured allowed root, browse root, or authorized My Genomes root (matching
// library_browse.py:state_dir_in_library_roots). Unverifiable containment also
// returns true, so callers cannot authorize work on an unprotected state directory.
func (s *Service) StateDirInAllowedRoots() bool {
	s.cfgMu.RLock()
	regPath := strings.TrimSpace(s.opts.RegistryPath)
	roots := append([]string(nil), s.opts.AllowedRoots...)
	browseRoots := append([]string(nil), s.opts.BrowseRoots...)
	mgRoot := s.opts.MyGenomesRoot
	s.cfgMu.RUnlock()
	normRoots := normalizeConfiguredRoots(roots)
	normMG := normalizeConfiguredPath(mgRoot)
	protected := append(effectiveScanRoots(normRoots, normMG), normalizeConfiguredRoots(browseRoots)...)
	overlap, err := stateDirOverlap(regPath, protected)
	if err != nil {
		_ = s.unverifiableOverlap()
	}
	return overlap || err != nil
}

var errUnverifiableOverlap = errors.New("state-directory overlap could not be verified")

func (s *Service) unverifiableOverlap() error {
	s.overlapLookupWarning.Do(func() {
		log.Print("wgsextractd: library and cache work deferred: state-directory overlap could not be verified")
	})
	return errUnverifiableOverlap
}

func (s *Service) maxEntriesBudget() int {
	s.cfgMu.RLock()
	n := s.opts.MaxEntries
	s.cfgMu.RUnlock()
	if n <= 0 {
		return MaxEntries
	}
	return n
}

// stateDirInRoots fails closed for callers that only need admission, not diagnostics.
func stateDirInRoots(regPath string, roots []string) bool {
	overlap, err := stateDirOverlap(regPath, roots)
	return overlap || err != nil
}

func stateDirOverlap(regPath string, roots []string) (bool, error) {
	normReg := normalizeConfiguredPath(regPath)
	if normReg == "" || len(roots) == 0 {
		return false, nil
	}
	stateDir := filepath.Dir(normReg)
	// Lexical overlap needs no filesystem access, including for missing folders.
	for _, r := range roots {
		if isPathWithinRoot(stateDir, r) {
			return true, nil
		}
	}
	var overlap bool
	err := dataless.WithoutMaterialization(func() error {
		realState, err := resolveOverlapPath(stateDir)
		if err != nil {
			return err
		}
		for _, r := range roots {
			realRoot, err := resolveOverlapPath(r)
			if err != nil {
				return err
			}
			if isPathWithinRoot(realState, realRoot) {
				overlap = true
				return nil
			}
		}
		return nil
	})
	return overlap, err
}

// resolveOverlapPath must run inside WithoutMaterialization. Missing directories
// are supported: use the protected-root resolver's symlink expansion to project
// their nonexistent suffix, rather than treating ENOENT as proof of non-overlap.
func resolveOverlapPath(path string) (string, error) {
	resolved, err := filepath.EvalSymlinks(path)
	if err == nil {
		return filepath.Clean(resolved), nil
	}
	if errors.Is(err, os.ErrNotExist) {
		if projected, ok := expandSymlinksIncludingDangling(path); ok {
			return projected, nil
		}
	}
	return "", err
}

// effectiveScanRoots returns the roots scanned for library inventory and catalog provenance:
// all normalized AllowedRoots plus MyGenomesRoot (if configured and not already nested inside
// an AllowedRoot), without adding MyGenomesRoot to browsable AllowedRoots.
func inventoryScanRoots(normRoots []string, normMG string, accessOnly bool) []string {
	if accessOnly {
		if normMG == "" {
			return nil
		}
		return []string{normMG}
	}
	return effectiveScanRoots(normRoots, normMG)
}

func effectiveScanRoots(normRoots []string, normMG string) []string {
	if normMG == "" {
		return normRoots
	}
	for _, r := range normRoots {
		if isPathWithinRoot(normMG, r) {
			return normRoots
		}
	}
	combined := make([]string, 0, len(normRoots)+1)
	combined = append(combined, normRoots...)
	combined = append(combined, normMG)
	return normalizeConfiguredRoots(combined)
}

// Invalidate clears the cached snapshot and directory listings (and synchronously drops any
// persisted warm snapshot on disk) so the next Snapshot re-walks disk while keeping per-file
// content caches keyed by path+FileStamp valid for unchanged files.
func (s *Service) Invalidate() {
	_ = s.invalidateCacheDurable()
}

// Stats returns cache hit/miss counters for telemetry and tests.
func (s *Service) Stats() CacheStats {
	return s.cache.snapshotStats()
}

func (s *Service) snapshotConfigWithGen() (Options, uint64) {
	s.cfgMu.RLock()
	cp := s.opts
	cp.AllowedRoots = append([]string(nil), s.opts.AllowedRoots...)
	if s.opts.BrowseRoots != nil {
		bcp := make([]string, len(s.opts.BrowseRoots))
		copy(bcp, s.opts.BrowseRoots)
		cp.BrowseRoots = bcp
	}
	cp.ReferenceRoots = append([]string(nil), s.opts.ReferenceRoots...)
	gen := s.cache.currentGen()
	s.cfgMu.RUnlock()
	return cp, gen
}

// ExternalMutationContext captures the library's version and configured roots while
// policyMu.RLock and scanMu.Lock are held.
type ExternalMutationContext struct {
	Version       string
	AllowedRoots  []string
	BrowseRoots   []string
	MyGenomesRoot string
	RegistryPath  string
}

// RunExternalMutation serializes an external library mutation (such as scan-plan import)
// with all native library mutations, snapshots, and root-policy revocations.
func (s *Service) RunExternalMutation(
	ctx context.Context,
	expectedVersion string,
	snapOpts SnapshotOptions,
	fn func(mctx ExternalMutationContext) error,
) (*LibraryRevision, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	if s.StateDirInAllowedRoots() {
		return nil, &APIError{
			Status:  403,
			Code:    "library_read_only",
			Message: "Library edits need state outside the genome folders.",
		}
	}

	opts, _ := s.snapshotConfigWithGen()
	if strings.TrimSpace(opts.RegistryPath) == "" {
		return nil, errLibraryReadOnly("Library imports require a configured library state path.")
	}
	inv, err := s.scanForMutationLocked(ctx)
	if err != nil {
		return nil, err
	}
	full, opts := inv.lib, inv.opts
	if expectedVersion != full.Version {
		return nil, errLibraryChanged("")
	}
	browse := opts.BrowseRoots
	if browse == nil {
		browse = opts.AllowedRoots
	}
	mctx := ExternalMutationContext{
		Version:       full.Version,
		AllowedRoots:  append([]string(nil), opts.AllowedRoots...),
		BrowseRoots:   append([]string(nil), browse...),
		MyGenomesRoot: opts.MyGenomesRoot,
		RegistryPath:  opts.RegistryPath,
	}
	// Reserve the guard before invoking code that can commit an invisible merge
	// or cancel its context. A failed callback consumes this version too: no
	// post-commit failure may leave the reviewed token usable for another write.
	inv.reg.Registration = nil
	inv.reg.Revision = newHexToken16()
	if err := inv.writeRegistry(ctx); err != nil {
		_ = s.invalidateCacheDurable()
		return nil, err
	}
	if err := fn(mctx); err != nil {
		_ = s.invalidateCacheDurable()
		return nil, err
	}
	if ierr := s.invalidateCacheDurable(); ierr != nil {
		return &LibraryRevision{Version: full.Version, RefreshRequired: true}, nil
	}
	fresh, _, _, _, _, _, _, ferr := s.loadFullSnapshotLocked(ctx, snapOpts, nil)
	if ferr != nil {
		return &LibraryRevision{Version: full.Version, RefreshRequired: true}, nil
	}
	return &LibraryRevision{Version: fresh.Version}, nil
}

// ResolvedFile describes a library file's private host location and metadata after
// enforcing visibility policy (including remote fail-closed checks when RedactRemote is true).
type ResolvedFile struct {
	ID        string
	Name      string
	Location  string
	SizeBytes int64
	Status    FileStatus
}

// Snapshot returns a consistent Library inventory for the configured allowed roots.
// Concurrent Snapshot calls with matching generation/epoch/enrichment options coalesce onto
// the same in-flight scan to avoid duplicate parallel HDD/NAS walks.
func (s *Service) Snapshot(ctx context.Context, snapOpts SnapshotOptions) (*Library, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		key := s.newInflightScanKey(snapOpts)

		var (
			flight *inflightScan
			other  *inflightScan
			joined bool
		)
		s.inflightMu.Lock()
		if s.inflight != nil {
			if s.inflight.key.satisfies(key) {
				flight = s.inflight
				joined = true
			} else {
				other = s.inflight
			}
		} else {
			flight = &inflightScan{
				key:  key,
				done: make(chan struct{}),
			}
			s.inflight = flight
		}
		s.inflightMu.Unlock()

		if other != nil {
			if s.onSingleflightWait != nil {
				s.onSingleflightWait()
			}
			select {
			case <-other.done:
				continue
			case <-ctx.Done():
				return nil, ctx.Err()
			}
		}

		if joined {
			if s.onSingleflightJoin != nil {
				s.onSingleflightJoin()
			}
			select {
			case <-flight.done:
			case <-ctx.Done():
				return nil, ctx.Err()
			}
			if flight.err != nil {
				if ctx.Err() != nil {
					return nil, ctx.Err()
				}
				if errors.Is(flight.err, ErrVisibilityPolicyUnavailable) && snapOpts.RedactRemote {
					return nil, flight.err
				}
				// Leader was canceled or failed on remote-only policy check; retry cleanly.
				continue
			}
			s.cache.mu.Lock()
			s.cache.stats.CoalescedScans++
			s.cache.mu.Unlock()
		} else {
			s.executeInflightScan(ctx, flight, snapOpts)
			if flight.err != nil {
				return nil, flight.err
			}
		}

		if snapOpts.RedactRemote && (flight.regStatus == RegistryOnlineOnly || flight.regStatus == RegistryUnreadable) {
			return nil, ErrVisibilityPolicyUnavailable
		}

		var proj *Library
		if snapOpts.IncludeUnlisted && !snapOpts.RedactRemote {
			if flight.desktopSnap != nil {
				proj = flight.desktopSnap.Clone()
			} else {
				proj = projectSnapshot(flight.full, snapOpts)
				if err := s.attachDesktopSelections(
					ctx,
					proj,
					flight.normRoots,
					flight.locs,
					flight.stamps,
					flight.opts.IsOnlineOnlyPath != nil,
					flight.isOnlineOnly,
				); err != nil {
					return nil, err
				}
				if err := ctx.Err(); err != nil {
					return nil, err
				}
				s.storeDesktopSnapshot(flight.full, proj, flight.startGen)
			}
		} else {
			proj = projectSnapshot(flight.full, snapOpts)
		}

		if s.cache.currentGen() != flight.startGen {
			continue
		}
		return proj, nil
	}
}

func (s *Service) storeDesktopSnapshot(full, proj *Library, expectedGen uint64) {
	if full == nil || proj == nil {
		return
	}
	s.cache.mu.Lock()
	var cb func()
	if s.cache.invalidationGen == expectedGen &&
		s.cache.lastBuiltGen == expectedGen &&
		s.cache.lastSnapshot == full {
		s.cache.lastDesktopSnapshot = proj.Clone()
		cb = s.cache.markDirtyLocked()
	}
	s.cache.mu.Unlock()
	s.cache.notifyDirty(cb)
}

func (s *Service) executeInflightScan(ctx context.Context, flight *inflightScan, snapOpts SnapshotOptions) {
	defer func() {
		s.inflightMu.Lock()
		if s.inflight == flight {
			s.inflight = nil
		}
		s.inflightMu.Unlock()
		close(flight.done)
	}()

	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	full, locs, stamps, normRoots, opts, startGen, isOnlineOnly, err := s.loadFullSnapshotLocked(ctx, snapOpts, &flight.regStatus)
	if err != nil {
		flight.err = err
		return
	}

	var (
		cachedDesktop  *Library
		desktopMatches bool
	)
	s.cache.mu.Lock()
	if s.cache.invalidationGen == startGen &&
		s.cache.lastBuiltGen == startGen &&
		s.cache.lastSnapshot == full &&
		s.cache.lastDesktopSnapshot != nil {
		cachedDesktop = s.cache.lastDesktopSnapshot
		desktopMatches = true
	}
	s.cache.mu.Unlock()

	flight.full = full
	flight.locs = locs
	flight.stamps = stamps
	flight.normRoots = normRoots
	flight.opts = opts
	flight.startGen = startGen
	flight.isOnlineOnly = isOnlineOnly

	if snapOpts.IncludeUnlisted && !snapOpts.RedactRemote {
		if desktopMatches && cachedDesktop != nil {
			flight.desktopSnap = cachedDesktop
		} else {
			desktopProj := full.Clone()
			if err := s.attachDesktopSelections(
				ctx,
				desktopProj,
				normRoots,
				locs,
				stamps,
				opts.IsOnlineOnlyPath != nil,
				isOnlineOnly,
			); err != nil {
				flight.err = err
				return
			}
			if err := ctx.Err(); err != nil {
				flight.err = err
				return
			}
			flight.desktopSnap = desktopProj
			s.storeDesktopSnapshot(full, desktopProj, startGen)
		}
	}
}

func (s *Service) triggerBackgroundRevalidation(snapOpts SnapshotOptions) {
	key := s.newInflightScanKey(snapOpts)

	s.inflightMu.Lock()
	if s.bgClosed || s.inflight != nil || s.bgCtx.Err() != nil {
		s.inflightMu.Unlock()
		return
	}
	flight := &inflightScan{
		key:  key,
		done: make(chan struct{}),
	}
	s.inflight = flight
	s.bgWG.Add(1)
	s.inflightMu.Unlock()

	bgOpts := snapOpts
	bgOpts.RedactRemote = false
	go func() {
		defer s.bgWG.Done()
		s.executeInflightScan(s.bgCtx, flight, bgOpts)
	}()
}

func buildSnapshotScopeFingerprint(
	opts Options,
	normRoots, normBrowseRoots, normRefRoots []string,
	normMG string,
	regRes RegistryReadResult,
	verdictsStamp *FileStamp,
) snapshotScopeFingerprint {
	var regRev string
	if regRes.File != nil {
		regRev = regRes.File.Revision
	}
	var regStampCopy *FileStamp
	if regRes.Stamp != nil {
		st := *regRes.Stamp
		regStampCopy = &st
	}
	var verdictsCopy *FileStamp
	if verdictsStamp != nil {
		st := *verdictsStamp
		verdictsCopy = &st
	}
	return snapshotScopeFingerprint{
		ScopeVersion:           warmScopeVersion,
		AllowedRootsAccessOnly: opts.AllowedRootsAccessOnly,
		Roots:                  append([]string(nil), normRoots...),
		BrowseRoots:            append([]string(nil), normBrowseRoots...),
		ReferenceRoots:         append([]string(nil), normRefRoots...),
		MyGenomesRoot:          normMG,
		WorkspaceDir:           opts.WorkspaceDir,
		RegistryPath:           opts.RegistryPath,
		RegistryStatus:         regRes.Status,
		RegistryStamp:          regStampCopy,
		RegistryRevision:       regRev,
		VerdictsStamp:          verdictsCopy,
		MaxDepth:               opts.MaxDepth,
		MaxEntries:             opts.MaxEntries,
		MaxFiles:               opts.MaxFiles,
	}
}

// SnapshotWithStale returns a Library inventory and whether it was served immediately from
// a cached in-memory or SSD-warmed snapshot while a deduplicated background revalidation runs.
// Remote requests (RedactRemote == true) NEVER receive a stale snapshot so newly hidden/removed
// people or unreadable catalogs cannot be disclosed; they always execute a fresh coalesced Snapshot.
func (s *Service) SnapshotWithStale(ctx context.Context, snapOpts SnapshotOptions, staleOK bool) (*Library, bool, error) {
	if !staleOK || snapOpts.RedactRemote {
		lib, err := s.Snapshot(ctx, snapOpts)
		return lib, false, err
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, false, err
	}

	opts, startGen := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	normRoots := normalizeConfiguredRoots(opts.AllowedRoots)
	normBrowseRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))
	normRefRoots := normalizeConfiguredRoots(opts.ReferenceRoots)
	normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
	regRes := ReadRegistryFile(ctx, opts.RegistryPath, isOnlineOnly)
	verdictsStamp, err := statOptionalRegularFile(variantVerdictsPathForRegistry(opts.RegistryPath))
	if err != nil {
		return nil, false, err
	}
	curScope := buildSnapshotScopeFingerprint(opts, normRoots, normBrowseRoots, normRefRoots, normMG, regRes, verdictsStamp)
	wantDesktop := snapOpts.IncludeUnlisted
	wantEnrichment := snapOpts.enrichmentMask()

	var candidate *Library
	s.cache.mu.Lock()
	if s.cache.invalidationGen == startGen {
		switch {
		case s.cache.lastSnapshot != nil &&
			s.cache.lastEnrichment.satisfies(wantEnrichment) &&
			sameSnapshotScope(s.cache.lastScope, curScope):
			if wantDesktop {
				if s.cache.lastDesktopSnapshot != nil {
					candidate = s.cache.lastDesktopSnapshot
				}
			} else {
				candidate = s.cache.lastSnapshot
			}
		case s.cache.warmSnapshot != nil &&
			s.cache.warmEnrichment.satisfies(wantEnrichment) &&
			sameSnapshotScope(s.cache.warmScope, curScope):
			if !wantDesktop || s.cache.warmHasDesktopSelections {
				candidate = s.cache.warmSnapshot
			}
		}
	}
	s.cache.mu.Unlock()

	if candidate == nil {
		lib, err := s.Snapshot(ctx, snapOpts)
		return lib, false, err
	}

	proj := projectSnapshot(candidate, snapOpts)
	// Stale inventory is useful immediately; stale filesystem explanations are not.
	proj.RootDiagnostics = nil
	if s.cache.currentGen() != startGen {
		lib, err := s.Snapshot(ctx, snapOpts)
		return lib, false, err
	}

	s.cache.mu.Lock()
	s.cache.stats.StaleSnapshotHits++
	s.cache.mu.Unlock()

	s.triggerBackgroundRevalidation(snapOpts)
	return proj, true, nil
}

// ResolveFileLocation resolves a library file ID to its private host location in one
// atomic library operation. When snapOpts.RedactRemote is true, it fails closed with
// ErrVisibilityPolicyUnavailable if the registry is unreadable or online-only, and
// withholds unlisted files, files belonging to people with unreadable catalogs, and
// files marked withholdRemote.
//
// Fast path: when a matching published snapshot already knows fileID, validate the
// registry stamp, every published directory/catalog stamp across scanRoots, and the
// target file's own path and stamp against immutable snapshot metadata without acquiring
// s.scanMu, reading live mutable scanCache.dirs, or revalidating unrelated library files.
// Any miss, stamp change, concurrent publish, or invalidation falls back to the full
// locked scan path.
func (s *Service) ResolveFileLocation(ctx context.Context, fileID string, snapOpts SnapshotOptions) (*ResolvedFile, error) {
	if fileID == "" {
		return nil, nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	if resolved, ok := s.tryResolveCachedFileLocation(ctx, fileID, snapOpts); ok {
		return resolved, nil
	}

	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	for {
		full, locs, _, _, _, startGen, _, err := s.loadFullSnapshotLocked(ctx, snapOpts, nil)
		if err != nil {
			return nil, err
		}
		resolved, _ := resolveVisibleFileFromFullWithFolder(full, locs, fileID, snapOpts.RedactRemote)
		if s.cache.currentGen() != startGen {
			continue
		}
		return resolved, nil
	}
}

func (s *Service) tryResolveCachedFileLocation(
	ctx context.Context,
	fileID string,
	snapOpts SnapshotOptions,
) (*ResolvedFile, bool) {
	opts, startGen := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	customOnlineHook := isOnlineOnly != nil
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	normRoots := normalizeConfiguredRoots(opts.AllowedRoots)
	normRefRoots := normalizeConfiguredRoots(opts.ReferenceRoots)
	normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
	scanRoots := effectiveScanRoots(normRoots, normMG)

	// Capture a single immutable publishedSnapshot pointer so concurrent in-progress
	// scans mutating s.cache.dirs can never mix directory/catalog stamps across generations.
	s.cache.mu.Lock()
	pub := s.cache.published
	if pub == nil ||
		pub.racilyClean ||
		s.cache.invalidationGen != startGen ||
		pub.builtGen != startGen ||
		pub.publishGen != s.cache.publishGen ||
		pub.truncated ||
		!sameStringSlice(pub.scope.Roots, normRoots) ||
		!sameStringSlice(pub.scope.ReferenceRoots, normRefRoots) ||
		pub.scope.MyGenomesRoot != normMG ||
		pub.scope.RegistryPath != opts.RegistryPath {
		s.cache.mu.Unlock()
		return nil, false
	}
	s.cache.mu.Unlock()

	// An assignment link may be outside the scanned tree. Only full validation
	// re-resolves it and checks whether the assignment still overrides an exclusion.
	for _, dep := range pub.externalDeps {
		if dep.IsAlias {
			return nil, false
		}
	}

	resolved, _ := resolveVisibleFileFromFullWithFolder(
		pub.snapshot,
		pub.locations,
		fileID,
		snapOpts.RedactRemote,
	)
	if resolved == nil || resolved.Status == FileStatus("being_made") {
		return nil, false
	}
	cachedStamp, hasStamp := pub.stamps[fileID]
	if !hasStamp {
		return nil, false
	}

	matchedRoot, rel := matchLongestScanRoot(resolved.Location, scanRoots)
	if matchedRoot == "" || rel == "" {
		return nil, false
	}
	parts := strings.Split(filepath.ToSlash(rel), "/")
	if len(parts) == 0 {
		return nil, false
	}

	// 1. Validate registry file stamp without parsing JSON or taking scanMu.
	if !validateRegistryStampUnchanged(ctx, opts.RegistryPath, pub.scope.RegistryStatus, pub.scope.RegistryStamp, customOnlineHook, isOnlineOnly) {
		return nil, false
	}

	// 2. Validate ALL published directories and catalog files across scanRoots (catching
	// cross-folder hidden records in sibling catalogs, newly added catalogs, and newly added
	// directories) plus the target file itself, without inspecting unrelated non-catalog files.
	isWithinRefRoot := func(dirPath string) bool {
		for _, refRoot := range normRefRoots {
			if isPathWithinRoot(dirPath, refRoot) {
				return true
			}
		}
		return false
	}

	validateCatalog := func(dirFD *os.File, dirPath string, sd publishedDirStamp) bool {
		if slices.Contains(sd.DeniedStatNames, GenomeConfigFileName) {
			return true
		}
		meta, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) {
				return !sd.HasCatalog
			}
			return false
		}
		if !sd.HasCatalog || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != sd.CatalogStamp {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(dirPath, GenomeConfigFileName)); oerr != nil || o {
				online = true
			}
		}
		return online == sd.CatalogOnline
	}

	validatedDirs := make(map[string]struct{}, len(pub.dirs))
	var validateDirTree func(dirFD *os.File, dirPath string) bool
	validateDirTree = func(dirFD *os.File, dirPath string) bool {
		if ctx.Err() != nil {
			return false
		}
		if isWithinRefRoot(dirPath) {
			return true
		}
		if _, done := validatedDirs[dirPath]; done {
			return true
		}
		sd, exists := pub.dirs[dirPath]
		if !exists || sd.HitEntryLimit {
			return false
		}
		dirMeta, err := confined.FileHandleMeta(dirFD)
		if err != nil || !dirMeta.IsDir {
			return false
		}
		if !sameDirStamp(stampFromMeta(dirMeta), sd.Stamp) {
			return false
		}
		validatedDirs[dirPath] = struct{}{}
		if sd.IsRefFolder {
			return true
		}
		if !validateDeniedStats(dirFD, sd.DeniedStatNames) || !validateCatalog(dirFD, dirPath, sd) {
			return false
		}
		for _, sub := range sd.Subdirs {
			childPath := filepath.Join(dirPath, sub)
			if isWithinRefRoot(childPath) {
				continue
			}
			childFD, oerr := s.openChildDir(dirFD, sub)
			if oerr != nil {
				if pub.stillSkippedLostFound(ctx, childPath, oerr) {
					continue
				}
				return false
			}
			childOK := validateDirTree(childFD, childPath)
			_ = childFD.Close()
			if !childOK {
				return false
			}
		}
		return true
	}

	ok := false
	scopeErr := dataless.WithoutMaterialization(func() error {
		if ctx.Err() != nil {
			return nil
		}
		for _, root := range scanRoots {
			if ctx.Err() != nil {
				return nil
			}
			if isWithinRefRoot(root) {
				continue
			}
			rootFD, err := confined.OpenDirNoFollow(root)
			if err != nil {
				if errors.Is(err, os.ErrNotExist) || unreadableLostFound(ctx, root, err) {
					if _, wasPublished := pub.dirs[root]; !wasPublished {
						continue
					}
				}
				return nil
			}
			treeOK := validateDirTree(rootFD, root)
			_ = rootFD.Close()
			if !treeOK {
				return nil
			}
		}

		// Validate the target file itself along its symlink-confined path.
		rootFD, err := confined.OpenDirNoFollow(matchedRoot)
		if err != nil {
			return nil
		}
		cur := rootFD
		defer func() {
			if cur != nil {
				_ = cur.Close()
			}
		}()

		for _, seg := range parts[:len(parts)-1] {
			if seg == "" || seg == "." || seg == ".." || ctx.Err() != nil {
				return nil
			}
			next, oerr := confined.OpenChildDirNoFollow(cur, seg)
			_ = cur.Close()
			cur = next
			if oerr != nil {
				return nil
			}
		}

		base := parts[len(parts)-1]
		if base == "" || base == "." || base == ".." {
			return nil
		}
		meta, serr := confined.StatChildNoFollow(cur, base)
		if serr != nil || meta.IsSymlink || !meta.IsRegular {
			return nil
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, resolved.Location); oerr != nil || o {
				online = true
			}
		}
		if stampFromMeta(meta) != cachedStamp || online != (resolved.Status == StatusOnlineOnly) {
			return nil
		}

		ok = true
		return nil
	})
	if scopeErr != nil || !ok {
		return nil, false
	}

	s.cache.mu.Lock()
	if s.cache.invalidationGen != startGen ||
		s.cache.publishGen != pub.publishGen ||
		s.cache.published != pub {
		s.cache.mu.Unlock()
		return nil, false
	}
	s.cache.stats.FileResolveHits++
	s.cache.mu.Unlock()
	return resolved, true
}

func matchLongestScanRoot(filePath string, scanRoots []string) (string, string) {
	var matchedRoot, rel string
	for _, root := range scanRoots {
		if !isPathWithinRoot(filePath, root) {
			continue
		}
		r, rerr := filepath.Rel(root, filePath)
		if rerr != nil || r == "." || r == "" || r == ".." || strings.HasPrefix(r, ".."+string(filepath.Separator)) {
			continue
		}
		if len(root) > len(matchedRoot) {
			matchedRoot = root
			rel = r
		}
	}
	return matchedRoot, rel
}

func validateRegistryStampUnchanged(
	ctx context.Context,
	registryPath string,
	cachedStatus RegistryReadStatus,
	cachedStamp *FileStamp,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	trimmed := strings.TrimSpace(registryPath)
	if trimmed == "" {
		return cachedStatus == RegistryAbsent
	}
	if IsNetworkPath(trimmed) {
		return false
	}
	abs, err := filepath.Abs(trimmed)
	if err != nil {
		return false
	}
	abs = filepath.Clean(abs)
	parentDir := filepath.Dir(abs)
	baseName := filepath.Base(abs)

	matched := false
	scopeErr := dataless.WithoutMaterialization(func() error {
		dirFD, derr := confined.OpenDirNoFollow(parentDir)
		if derr != nil {
			if errors.Is(derr, os.ErrNotExist) {
				matched = cachedStatus == RegistryAbsent
			}
			return nil
		}
		defer dirFD.Close()

		meta, serr := confined.StatChildNoFollow(dirFD, baseName)
		if serr != nil {
			if errors.Is(serr, os.ErrNotExist) {
				matched = cachedStatus == RegistryAbsent
			}
			return nil
		}
		if meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly {
			return nil
		}
		if customOnlineHook || runtime.GOOS == "windows" {
			if o, oerr := isOnlineOnly(ctx, abs); oerr != nil || o {
				return nil
			}
		}
		if cachedStatus != RegistryOK || cachedStamp == nil {
			return nil
		}
		matched = stampFromMeta(meta) == *cachedStamp
		return nil
	})
	return scopeErr == nil && matched
}

func resolveVisibleFileFromFullWithFolder(full *Library, locs map[string]string, fileID string, redactRemote bool) (*ResolvedFile, string) {
	if full == nil || fileID == "" {
		return nil, ""
	}
	makeResolved := func(f LibraryFile) *ResolvedFile {
		if redactRemote && f.withholdRemote {
			return nil
		}
		loc := f.Location
		if loc == "" && locs != nil {
			loc = locs[f.ID]
		}
		if loc == "" {
			return nil
		}
		return &ResolvedFile{
			ID:        f.ID,
			Name:      f.Name,
			Location:  loc,
			SizeBytes: f.SizeBytes,
			Status:    f.Status,
		}
	}
	for _, f := range full.Unassigned {
		if f.ID == fileID {
			return makeResolved(f), ""
		}
	}
	for _, p := range full.People {
		if redactRemote && p.CatalogUnreadable {
			continue
		}
		for _, f := range p.Files {
			if f.ID == fileID {
				return makeResolved(f), p.Location
			}
		}
	}
	return nil, ""
}

func (s *Service) loadFullSnapshotLocked(
	ctx context.Context,
	snapOpts SnapshotOptions,
	registryStatus *RegistryReadStatus,
) (
	*Library,
	map[string]string,
	map[string]FileStamp,
	[]string,
	Options,
	uint64,
	func(context.Context, string) (bool, error),
	error,
) {
	for {
		if err := ctx.Err(); err != nil {
			return nil, nil, nil, nil, Options{}, 0, nil, err
		}

		opts, startGen := s.snapshotConfigWithGen()
		isOnlineOnly := opts.IsOnlineOnlyPath
		if isOnlineOnly == nil {
			isOnlineOnly = dataless.IsOnlineOnlyPath
		}
		observedAtNs := s.observationNs()

		normRoots := normalizeConfiguredRoots(opts.AllowedRoots)
		normBrowseRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))
		normRefRoots := normalizeConfiguredRoots(opts.ReferenceRoots)
		normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
		scanRoots := inventoryScanRoots(normRoots, normMG, opts.AllowedRootsAccessOnly)

		// Read optional library.json and distinguish absent vs unavailable policy.
		regRes := ReadRegistryFile(ctx, opts.RegistryPath, isOnlineOnly)
		// Coalesced remote requests need the actual status even when no snapshot is published.
		if registryStatus != nil {
			*registryStatus = regRes.Status
		}
		if snapOpts.RedactRemote && (regRes.Status == RegistryOnlineOnly || regRes.Status == RegistryUnreadable) {
			return nil, nil, nil, nil, Options{}, 0, nil, ErrVisibilityPolicyUnavailable
		}
		verdictsStamp, err := statOptionalRegularFile(variantVerdictsPathForRegistry(opts.RegistryPath))
		if err != nil {
			return nil, nil, nil, nil, Options{}, 0, nil, err
		}
		curScope := buildSnapshotScopeFingerprint(opts, normRoots, normBrowseRoots, normRefRoots, normMG, regRes, verdictsStamp)

		wantEnrichment := snapOpts.enrichmentMask()

		s.cache.mu.Lock()
		pub := s.cache.published
		canFastCheck := s.cache.lastSnapshot != nil &&
			pub != nil &&
			!pub.racilyClean &&
			!pub.checksIncomplete &&
			pub.snapshot == s.cache.lastSnapshot &&
			pub.builtGen == startGen &&
			pub.publishGen == s.cache.publishGen &&
			s.cache.invalidationGen == startGen &&
			s.cache.lastBuiltGen == startGen &&
			s.cache.lastJobEpoch == snapOpts.JobEpoch &&
			s.cache.lastEnrichment.satisfies(wantEnrichment) &&
			sameSnapshotScope(s.cache.lastScope, curScope)
		s.cache.mu.Unlock()

		if canFastCheck {
			if s.validateCachedTree(ctx, pub, scanRoots, opts.Workers, opts.IsOnlineOnlyPath != nil, isOnlineOnly) {
				s.cache.mu.Lock()
				if s.cache.invalidationGen != startGen ||
					s.cache.publishGen != pub.publishGen ||
					s.cache.published != pub ||
					s.cache.lastSnapshot != pub.snapshot {
					s.cache.mu.Unlock()
					continue
				}
				s.cache.stats.SnapshotHits++
				cached := pub.snapshot
				locs := pub.locations
				stamps := pub.stamps
				s.cache.mu.Unlock()
				return cached, locs, stamps, normRoots, opts, startGen, isOnlineOnly, nil
			}
		}

		s.cache.mu.Lock()
		if s.cache.invalidationGen != startGen {
			s.cache.mu.Unlock()
			continue
		}
		s.cache.stats.SnapshotMisses++
		s.cache.mu.Unlock()

		dirsMutated := false
		clearUnpublished := func() {
			if dirsMutated {
				s.cache.clearSnapshotsIfGen(startGen)
			}
		}

		full, locs, stamps, assembly, pubDirs, err := s.scanAndBuild(ctx, opts, startGen, observedAtNs, normRoots, scanRoots, normRefRoots, normMG, regRes.File, isOnlineOnly, &dirsMutated)
		if err != nil {
			clearUnpublished()
			return nil, nil, nil, nil, Options{}, 0, nil, err
		}
		extDeps := assembly.externalDeps
		if snapOpts.CoverageLookup != nil {
			if err := s.applyCoverageEnrichment(
				ctx,
				full,
				locs,
				stamps,
				opts,
				scanRoots,
				opts.IsOnlineOnlyPath != nil,
				isOnlineOnly,
				snapOpts.CoverageLookup,
			); err != nil {
				clearUnpublished()
				return nil, nil, nil, nil, Options{}, 0, nil, err
			}
		}
		if snapOpts.SexLookup != nil {
			if err := s.applySexEnrichment(
				ctx,
				full,
				locs,
				stamps,
				opts,
				scanRoots,
				opts.IsOnlineOnlyPath != nil,
				isOnlineOnly,
				snapOpts.SexLookup,
			); err != nil {
				clearUnpublished()
				return nil, nil, nil, nil, Options{}, 0, nil, err
			}
		}
		if snapOpts.LineageLookup != nil {
			var sortRoots []string
			if regRes.Status == RegistryOK || regRes.Status == RegistryAbsent {
				sortRoots = normRoots
			}
			s.applyLineageEnrichment(ctx, full, locs, stamps, opts, sortRoots, snapOpts.LineageLookup)
		}
		if err := ctx.Err(); err != nil {
			clearUnpublished()
			return nil, nil, nil, nil, Options{}, 0, nil, err
		}

		s.cache.mu.Lock()
		if s.cache.invalidationGen != startGen {
			s.cache.mu.Unlock()
			// Configuration or cache was invalidated while this scan ran: discard obsolete result and retry.
			continue
		}
		if pubDirs == nil {
			s.cache.mu.Unlock()
			s.cache.clearSnapshotsIfGen(startGen)
			return full, locs, stamps, normRoots, opts, startGen, isOnlineOnly, nil
		}
		s.cache.publishGen++
		s.cache.published = &publishedSnapshot{
			publishGen:       s.cache.publishGen,
			builtGen:         startGen,
			snapshot:         full,
			locations:        locs,
			stamps:           stamps,
			externalDeps:     append([]externalDepCheck(nil), extDeps...),
			scope:            curScope,
			dirs:             pubDirs,
			truncated:        full.Truncated,
			racilyClean:      publishedStampsRacilyClean(pubDirs, extDeps, curScope, observedAtNs),
			checksIncomplete: assembly.checksIncomplete,
		}
		s.cache.lastSnapshot = full
		s.cache.lastDesktopSnapshot = nil
		s.cache.warmSnapshot = nil
		s.cache.warmScope = snapshotScopeFingerprint{}
		s.cache.warmHasDesktopSelections = false
		s.cache.warmEnrichment = 0
		s.cache.lastLocations = locs
		s.cache.lastStamps = stamps
		s.cache.lastExternalDeps = extDeps
		s.cache.lastScope = curScope
		s.cache.lastJobEpoch = snapOpts.JobEpoch
		s.cache.lastEnrichment = wantEnrichment
		s.cache.lastBuiltGen = startGen
		cb := s.cache.markDirtyLocked()
		s.cache.mu.Unlock()
		s.cache.notifyDirty(cb)

		return full, locs, stamps, normRoots, opts, startGen, isOnlineOnly, nil
	}
}

type scannerRootAlias struct {
	canonical string
	raw       string
}

func configuredRootAliases(opts Options) []scannerRootAlias {
	var rawRoots []string
	rawRoots = append(rawRoots, opts.AllowedRoots...)
	if opts.MyGenomesRoot != "" {
		rawRoots = append(rawRoots, opts.MyGenomesRoot)
	}
	var aliases []scannerRootAlias
	seen := make(map[string]struct{})
	for _, raw := range rawRoots {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" {
			continue
		}
		absRaw, err := filepath.Abs(trimmed)
		if err != nil {
			continue
		}
		cleanRaw := filepath.Clean(absRaw)
		canon := normalizeConfiguredPath(trimmed)
		if canon == "" || PathKey(cleanRaw) == PathKey(canon) {
			continue
		}
		key := PathKey(canon) + "\x00" + PathKey(cleanRaw)
		if _, dup := seen[key]; dup {
			continue
		}
		seen[key] = struct{}{}
		aliases = append(aliases, scannerRootAlias{canonical: canon, raw: cleanRaw})
	}
	return aliases
}

func aliasesForTargetPath(targetPath string, rootAliases []scannerRootAlias) []string {
	if len(rootAliases) == 0 {
		return nil
	}
	var out []string
	for _, ra := range rootAliases {
		if !isPathWithinRoot(targetPath, ra.canonical) {
			continue
		}
		rel, err := filepath.Rel(ra.canonical, targetPath)
		if err != nil || rel == "" || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			continue
		}
		out = append(out, filepath.Join(ra.raw, rel))
	}
	return out
}

func (s *Service) applyCoverageEnrichment(
	ctx context.Context,
	full *Library,
	locs map[string]string,
	stamps map[string]FileStamp,
	opts Options,
	scanRoots []string,
	overrideOnlineOnly bool,
	isOnlineOnly func(context.Context, string) (bool, error),
	lookup CoverageLookupFunc,
) error {
	if full == nil || lookup == nil {
		return ctx.Err()
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	rootAliases := configuredRootAliases(opts)
	byID := make(map[string]*LibraryFile)
	targets := make([]CoverageFileTarget, 0)
	collect := func(files []LibraryFile) {
		for i := range files {
			f := &files[i]
			if (f.Kind != KindBAM && f.Kind != KindCRAM) || f.Status == StatusOnlineOnly || f.OnlineOnly {
				continue
			}
			path, ok := locs[f.ID]
			if !ok || path == "" {
				continue
			}
			stamp, hasStamp := stamps[f.ID]
			if !hasStamp {
				continue
			}
			byID[f.ID] = f
			targets = append(targets, CoverageFileTarget{
				FileID:  f.ID,
				Path:    path,
				Aliases: aliasesForTargetPath(path, rootAliases),
				Stamp:   stamp,
			})
		}
	}
	collect(full.Unassigned)
	for i := range full.People {
		collect(full.People[i].Files)
	}
	if len(targets) == 0 {
		return ctx.Err()
	}

	fingerprintFn := func(path string, stamp FileStamp) string {
		return s.computeConfinedFingerprint(ctx, scanRoots, path, stamp, overrideOnlineOnly, isOnlineOnly)
	}
	summaries := lookup(ctx, targets, fingerprintFn)
	if err := ctx.Err(); err != nil {
		return err
	}
	for fileID, summary := range summaries {
		if summary == nil {
			continue
		}
		f, ok := byID[fileID]
		if !ok {
			continue
		}
		cloned := summary.Clone()
		f.Coverage = cloned
		if cloned.MeanDepth != nil {
			v := *cloned.MeanDepth
			f.Depth = &v
		}
		f.DepthEstimated = cloned.DepthMethod == "sampled_windows"
		if cloned.SexEvidence != nil {
			applyObservedSex(f, cloned.SexEvidence)
		}
	}
	for i := range full.People {
		for j := range full.People[i].Files {
			if summary := summaries[full.People[i].Files[j].ID]; summary != nil && summary.SexEvidence != nil && sexEvidenceSupported(*summary.SexEvidence) {
				SummarizePersonSex(&full.People[i])
				break
			}
		}
	}
	return nil
}

func applyObservedSex(f *LibraryFile, observed *LibrarySex) bool {
	return applyObservedSexWithOptions(f, observed, false)
}

func applyObservedSexWithOptions(f *LibraryFile, observed *LibrarySex, overwriteObserved bool) bool {
	if f == nil || observed == nil || !sexEvidenceSupported(*observed) {
		return false
	}
	if !overwriteObserved && f.ObservedSex != nil && sexEvidenceSupported(*f.ObservedSex) {
		return false
	}
	obs := observed.Clone()
	obs.Declared = false
	f.ObservedSex = obs
	if f.SexEvidence == nil || !f.SexEvidence.Declared {
		if overwriteObserved || f.SexEvidence == nil || !sexEvidenceSupported(*f.SexEvidence) {
			f.Sex = obs.Value
			f.SexEvidence = obs.Clone()
		}
	}
	return true
}

func isSexEnrichableKind(kind FileKind) bool {
	switch kind {
	case KindBAM, KindCRAM, KindVCF, KindGVCF, KindRAW, KindCFASTA:
		return true
	default:
		return false
	}
}

func (s *Service) applySexEnrichment(
	ctx context.Context,
	full *Library,
	locs map[string]string,
	stamps map[string]FileStamp,
	opts Options,
	scanRoots []string,
	overrideOnlineOnly bool,
	isOnlineOnly func(context.Context, string) (bool, error),
	lookup SexLookupFunc,
) error {
	if full == nil || lookup == nil {
		return ctx.Err()
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	rootAliases := configuredRootAliases(opts)
	byID := make(map[string]*LibraryFile)
	personIdxByFileID := make(map[string]int)
	targets := make([]CoverageFileTarget, 0)
	collect := func(files []LibraryFile, personIdx int) {
		for i := range files {
			f := &files[i]
			if !isSexEnrichableKind(f.Kind) || f.Status == StatusOnlineOnly || f.OnlineOnly {
				continue
			}
			path, ok := locs[f.ID]
			if !ok || path == "" {
				continue
			}
			stamp, hasStamp := stamps[f.ID]
			if !hasStamp {
				continue
			}
			byID[f.ID] = f
			if personIdx >= 0 {
				personIdxByFileID[f.ID] = personIdx
			}
			targets = append(targets, CoverageFileTarget{
				FileID:  f.ID,
				Path:    path,
				Aliases: aliasesForTargetPath(path, rootAliases),
				Stamp:   stamp,
			})
		}
	}
	collect(full.Unassigned, -1)
	for i := range full.People {
		collect(full.People[i].Files, i)
	}
	if len(targets) == 0 {
		return ctx.Err()
	}

	fingerprintFn := func(path string, stamp FileStamp) string {
		return s.computeConfinedFingerprint(ctx, scanRoots, path, stamp, overrideOnlineOnly, isOnlineOnly)
	}
	evidences := lookup(ctx, targets, fingerprintFn)
	if err := ctx.Err(); err != nil {
		return err
	}
	dirtyPeople := make(map[int]struct{})
	for fileID, ev := range evidences {
		if ev == nil {
			continue
		}
		f, ok := byID[fileID]
		if !ok {
			continue
		}
		if applyObservedSexWithOptions(f, ev, true) {
			if pIdx, hasPerson := personIdxByFileID[fileID]; hasPerson {
				dirtyPeople[pIdx] = struct{}{}
			}
		}
	}
	for pIdx := range dirtyPeople {
		SummarizePersonSex(&full.People[pIdx])
	}
	return nil
}

func parseLineageOrderTime(ns int64, ts string) (time.Time, bool) {
	if ns != 0 {
		return time.Unix(0, ns).UTC(), true
	}
	if ts == "" {
		return time.Time{}, false
	}
	parsed, err := time.Parse(time.RFC3339Nano, ts)
	if err != nil {
		return time.Time{}, false
	}
	return parsed.UTC(), true
}

func lineageResultNewer(a, b LineageResult) bool {
	aHasSeq := a.FinishedSeq > 0
	bHasSeq := b.FinishedSeq > 0
	if aHasSeq != bHasSeq {
		return aHasSeq
	}
	if aHasSeq && a.FinishedSeq != b.FinishedSeq {
		return a.FinishedSeq > b.FinishedSeq
	}
	at, aValid := parseLineageOrderTime(a.FinishedNs, a.Finished)
	bt, bValid := parseLineageOrderTime(b.FinishedNs, b.Finished)
	if aValid != bValid {
		return aValid
	}
	if aValid {
		if cmp := at.Compare(bt); cmp != 0 {
			return cmp > 0
		}
	}
	if a.Finished != b.Finished {
		return a.Finished > b.Finished
	}
	return a.JobID > b.JobID
}

func (s *Service) applyLineageEnrichment(
	ctx context.Context,
	full *Library,
	locs map[string]string,
	stamps map[string]FileStamp,
	opts Options,
	sortRoots []string,
	lookup LineageLookupFunc,
) {
	if full == nil || lookup == nil || ctx.Err() != nil {
		return
	}
	results := lookup(ctx)
	if len(results) == 0 || ctx.Err() != nil {
		return
	}
	rootAliases := configuredRootAliases(opts)
	byPathKey := make(map[string]*LibraryFile)
	collectionOf := make(map[string]int)
	collection := 0
	register := func(files []LibraryFile, eligible bool) {
		collection++
		for i := range files {
			f := &files[i]
			loc := locs[f.ID]
			if loc == "" {
				continue
			}
			if eligible {
				collectionOf[f.ID] = collection
			}
			byPathKey[PathKey(loc)] = f
			for _, alias := range aliasesForTargetPath(loc, rootAliases) {
				byPathKey[PathKey(alias)] = f
			}
		}
	}
	for i := range full.People {
		register(full.People[i].Files, !full.People[i].CatalogUnreadable)
	}
	register(full.Unassigned, true)
	register(full.Unlisted, false)

	resolveFile := func(rawPath string) *LibraryFile {
		if rawPath == "" {
			return nil
		}
		if f, ok := byPathKey[PathKey(rawPath)]; ok {
			return f
		}
		if resolved, err := filepath.EvalSymlinks(rawPath); err == nil {
			if f, ok := byPathKey[PathKey(resolved)]; ok {
				return f
			}
		}
		return nil
	}

	latest := make(map[string]LineageResult)
	for _, res := range results {
		out := resolveFile(res.OutputPath)
		if out == nil {
			continue
		}
		if res.OutputSize != nil {
			if st, ok := stamps[out.ID]; ok && st.Size != *res.OutputSize {
				continue
			}
		}
		prev, hasPrev := latest[out.ID]
		if !hasPrev || lineageResultNewer(res, prev) {
			latest[out.ID] = res
		}
	}
	for outID, res := range latest {
		out := resolveFile(res.OutputPath)
		if out == nil || out.ID != outID {
			continue
		}
		out.Job = res.JobID
		sourceSeen := make(map[string]struct{})
		allMatched := len(res.SourcePaths) > 0
		for _, sp := range res.SourcePaths {
			src := resolveFile(sp)
			if src == nil || src.ID == out.ID {
				allMatched = false
				continue
			}
			if _, dup := sourceSeen[src.ID]; dup {
				continue
			}
			sourceSeen[src.ID] = struct{}{}
			out.SourceIDs = append(out.SourceIDs, src.ID)
			src.ResultIDs = append(src.ResultIDs, out.ID)
			if res.Op == "vcf/sort" && collectionOf[src.ID] != 0 && collectionOf[src.ID] == collectionOf[out.ID] &&
				verifiedSortedVCFCopy(ctx, res, src, out, stamps, sortRoots, opts.IsOnlineOnlyPath) {
				markVCFCovered(src, out.ID)
			}
		}
		if res.CompleteSources && allMatched && len(out.SourceIDs) > 0 {
			out.SourcesComplete = true
		}
	}
	sortAll := func(files []LibraryFile) {
		for i := range files {
			if len(files[i].SourceIDs) > 1 {
				sort.Strings(files[i].SourceIDs)
			}
			if len(files[i].ResultIDs) > 1 {
				sort.Strings(files[i].ResultIDs)
			}
		}
	}
	for i := range full.People {
		sortAll(full.People[i].Files)
	}
	sortAll(full.Unassigned)
	sortAll(full.Unlisted)
}

func (s *Service) computeConfinedFingerprint(
	ctx context.Context,
	scanRoots []string,
	filePath string,
	expectedStamp FileStamp,
	overrideOnlineOnly bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) string {
	if ctx.Err() != nil {
		return ""
	}
	if fp, ok := s.cache.getFingerprint(filePath, expectedStamp); ok {
		return fp
	}
	if overrideOnlineOnly && isOnlineOnly != nil {
		if offline, err := isOnlineOnly(ctx, filePath); err != nil || offline {
			return ""
		}
	}
	var matchedRoot, rel string
	for _, root := range scanRoots {
		if !isPathWithinRoot(filePath, root) {
			continue
		}
		r, rerr := filepath.Rel(root, filePath)
		if rerr != nil || r == "." || r == "" || r == ".." || strings.HasPrefix(r, ".."+string(filepath.Separator)) {
			continue
		}
		if len(root) > len(matchedRoot) {
			matchedRoot = root
			rel = r
		}
	}
	if matchedRoot == "" || rel == "" {
		return ""
	}
	parts := strings.Split(filepath.ToSlash(rel), "/")
	if len(parts) == 0 {
		return ""
	}

	rootFD, err := confined.OpenDirNoFollow(matchedRoot)
	if err != nil {
		return ""
	}
	cur := rootFD
	defer func() {
		if cur != nil {
			_ = cur.Close()
		}
	}()
	for _, seg := range parts[:len(parts)-1] {
		if seg == "" || seg == "." || seg == ".." {
			return ""
		}
		next, oerr := confined.OpenChildDirNoFollow(cur, seg)
		_ = cur.Close()
		cur = next
		if oerr != nil {
			return ""
		}
	}
	base := parts[len(parts)-1]
	observedAtNs := s.observationNs()
	fp, err := ComputeFingerprint(cur, base)
	if err != nil || fp == "" {
		return ""
	}
	meta, serr := confined.StatChildNoFollow(cur, base)
	if serr != nil || !meta.IsRegular || meta.IsOnlineOnly || stampFromMeta(meta) != expectedStamp {
		return ""
	}
	s.cache.putFingerprint(filePath, expectedStamp, fp, observedAtNs)
	return fp
}

func projectSnapshot(full *Library, opts SnapshotOptions) *Library {
	if opts.RedactRemote {
		return full.RedactForRemote()
	}
	if !opts.IncludeUnlisted {
		return full.RedactForSummary()
	}
	return full.Clone()
}

// BrowseRoots returns the configured browse roots (falling back to AllowedRoots when nil).
func (s *Service) BrowseRoots() []string {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	if s.opts.BrowseRoots != nil {
		out := make([]string, len(s.opts.BrowseRoots))
		copy(out, s.opts.BrowseRoots)
		return out
	}
	return append([]string(nil), s.opts.AllowedRoots...)
}

func effectiveBrowseRoots(opts Options) []string {
	if opts.BrowseRoots != nil {
		return opts.BrowseRoots
	}
	return opts.AllowedRoots
}

// normalizeConfiguredPath cleans an approved path WITHOUT calling EvalSymlinks or
// trimming whitespace so that exact POSIX spellings (e.g. "data " vs "data") are
// preserved and replacing a configured root or ancestor with a symlink is refused.
func normalizeConfiguredPath(raw string) string {
	if raw == "" || IsNetworkPath(raw) || strings.ContainsRune(raw, 0) {
		return ""
	}
	abs, err := filepath.Abs(raw)
	if err != nil {
		return ""
	}
	return filepath.Clean(abs)
}

func normalizeConfiguredRoots(roots []string) []string {
	seen := make(map[string]struct{}, len(roots))
	out := make([]string, 0, len(roots))
	for _, raw := range roots {
		norm := normalizeConfiguredPath(raw)
		if norm == "" {
			continue
		}
		if _, dup := seen[norm]; dup {
			continue
		}
		seen[norm] = struct{}{}
		out = append(out, norm)
	}
	// Longest path (most path components) first, matching library.py.
	sort.Slice(out, func(i, j int) bool {
		pi := strings.Count(out[i], string(filepath.Separator))
		pj := strings.Count(out[j], string(filepath.Separator))
		if pi != pj {
			return pi > pj
		}
		return out[i] < out[j]
	})
	return out
}

// Losing access to a previously scanned folder must still invalidate its files.
func (pub *publishedSnapshot) stillSkippedLostFound(ctx context.Context, path string, err error) bool {
	_, scanned := pub.dirs[path]
	return !scanned && unreadableLostFound(ctx, path, err)
}

// validateCachedTree checks that every published directory, config file, genomic file,
// rejected content-dependent candidate, and index sidecar in normRoots still has the exact
// same kernel stat metadata as the immutable publishedSnapshot without running ReadDir,
// opening file content, or reading mutable live scanCache.dirs.
// Returns false on any detected change, error, or symlink swap.
func (s *Service) validateCachedTree(
	ctx context.Context,
	pub *publishedSnapshot,
	normRoots []string,
	workers int,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	if pub == nil {
		return false
	}
	pubDirs := pub.dirs
	extDeps := pub.externalDeps

	var validateDir func(dirFD *os.File, dirPath string, allowParallel bool) bool
	validateDir = func(dirFD *os.File, dirPath string, allowParallel bool) bool {
		if ctx.Err() != nil {
			return false
		}
		entry, ok := pubDirs[dirPath]
		if !ok {
			return false
		}
		if entry.HitEntryLimit || entry.RetryInspection {
			return false
		}
		dirMeta, err := confined.FileHandleMeta(dirFD)
		if err != nil || !dirMeta.IsDir {
			return false
		}
		curDirStamp := stampFromMeta(dirMeta)
		if !sameDirStamp(curDirStamp, entry.Stamp) {
			return false
		}
		if entry.IsRefFolder {
			return true
		}

		if !s.validatePublishedDir(ctx, dirFD, entry, customOnlineHook, isOnlineOnly) {
			return false
		}

		// Validate child subdirectories via handle-relative OpenChildDirNoFollow.
		if allowParallel && workers > 1 && len(entry.Subdirs) > 1 {
			w := workers
			if w > len(entry.Subdirs) {
				w = len(entry.Subdirs)
			}
			subCh := make(chan string, len(entry.Subdirs))
			for _, sub := range entry.Subdirs {
				subCh <- sub
			}
			close(subCh)

			var failed sync.Once
			allOK := true
			var failMu sync.Mutex
			isFailed := func() bool {
				failMu.Lock()
				v := !allOK
				failMu.Unlock()
				return v
			}
			markFail := func() {
				failed.Do(func() {
					failMu.Lock()
					allOK = false
					failMu.Unlock()
				})
			}

			err := runScanWorkers(w, func() error {
				for sub := range subCh {
					if isFailed() || ctx.Err() != nil {
						return nil
					}
					childFD, err := s.openChildDir(dirFD, sub)
					if err != nil {
						if pub.stillSkippedLostFound(ctx, filepath.Join(dirPath, sub), err) {
							continue
						}
						markFail()
						return nil
					}
					ok := validateDir(childFD, filepath.Join(dirPath, sub), false)
					_ = childFD.Close()
					if !ok {
						markFail()
						return nil
					}
				}
				return nil
			})
			return err == nil && !isFailed()
		}

		for _, sub := range entry.Subdirs {
			childFD, err := s.openChildDir(dirFD, sub)
			if err != nil {
				if pub.stillSkippedLostFound(ctx, filepath.Join(dirPath, sub), err) {
					continue
				}
				return false
			}
			ok := validateDir(childFD, filepath.Join(dirPath, sub), false)
			_ = childFD.Close()
			if !ok {
				return false
			}
		}
		return true
	}

	valid := true
	scopeErr := dataless.WithoutMaterialization(func() error {
		for _, root := range normRoots {
			rootFD, err := confined.OpenDirNoFollow(root)
			if err != nil {
				if pub.stillSkippedLostFound(ctx, root, err) {
					continue
				}
				if errors.Is(err, os.ErrNotExist) {
					if _, wasCached := pubDirs[root]; !wasCached {
						hadMissingDiagnostic := false
						for _, diagnostic := range pub.snapshot.RootDiagnostics {
							if normalizeConfiguredPath(diagnostic.Root) != root {
								continue
							}
							if diagnostic.Reason != "missing" {
								valid = false
								return nil
							}
							hadMissingDiagnostic = true
						}
						if hadMissingDiagnostic == uncreatedMyGenomesRoot(root, pub.scope.MyGenomesRoot, pub.scope.WorkspaceDir) {
							valid = false
							return nil
						}
						continue
					}
				}
				valid = false
				return nil
			}
			ok := validateDir(rootFD, root, true)
			_ = rootFD.Close()
			if !ok {
				valid = false
				return nil
			}
		}
		if !valid {
			return nil
		}
		for _, dep := range extDeps {
			if ctx.Err() != nil {
				valid = false
				return nil
			}
			if dep.IsAlias {
				parts := strings.Split(dep.AliasRel, "/")
				rootFD, parentFD, resParts, vis, oerr := openBrowseDirResolved(dep.AliasRoot, parts[:len(parts)-1])
				if oerr != nil {
					if dep.Exists {
						valid = false
						return nil
					}
					continue
				}
				_, closeFDs, _, targetFull, meta, serr := resolveBrowseChild(dep.AliasRoot, rootFD, parentFD, resParts, parts[len(parts)-1], vis)
				for i := len(closeFDs) - 1; i >= 0; i-- {
					_ = closeFDs[i].Close()
				}
				if parentFD != rootFD {
					_ = parentFD.Close()
				}
				_ = rootFD.Close()
				if serr != nil || meta.IsSymlink || !meta.IsRegular {
					if dep.Exists {
						valid = false
						return nil
					}
					continue
				}
				if !dep.Exists || PathKey(targetFull) != PathKey(dep.AliasTarget) {
					valid = false
					return nil
				}
				online := meta.IsOnlineOnly
				if !online && (customOnlineHook || runtime.GOOS == "windows") {
					if o, oerr := isOnlineOnly(ctx, targetFull); oerr != nil || o {
						online = true
					}
				}
				if online != dep.OnlineOnly || stampFromMeta(meta) != dep.Stamp {
					valid = false
					return nil
				}
				continue
			}
			parentFD, oerr := confined.OpenDirNoFollow(filepath.Dir(dep.Path))
			if oerr != nil {
				if dep.Exists {
					valid = false
					return nil
				}
				continue
			}
			meta, serr := confined.StatChildNoFollow(parentFD, filepath.Base(dep.Path))
			_ = parentFD.Close()
			if serr != nil || meta.IsSymlink || !meta.IsRegular {
				if dep.Exists {
					valid = false
					return nil
				}
				continue
			}
			if !dep.Exists {
				valid = false
				return nil
			}
			online := meta.IsOnlineOnly
			if !online && (customOnlineHook || runtime.GOOS == "windows") {
				if o, oerr := isOnlineOnly(ctx, dep.Path); oerr != nil || o {
					online = true
				}
			}
			if online != dep.OnlineOnly || stampFromMeta(meta) != dep.Stamp {
				valid = false
				return nil
			}
		}
		return nil
	})
	return scopeErr == nil && valid && ctx.Err() == nil
}

type scannedDirResult struct {
	entry     *cachedDirEntry
	workspace *SampleWorkspace
	root      string
}

func isResourceExhaustionErr(err error) bool {
	return errors.Is(err, syscall.EMFILE) || errors.Is(err, syscall.ENFILE) || errors.Is(err, syscall.ENOMEM)
}

func runScanWorkers(workers int, work func() error) error {
	var wg sync.WaitGroup
	var once sync.Once
	var scopeErr error
	for range workers {
		wg.Go(func() {
			if err := dataless.WithoutMaterialization(work); err != nil {
				once.Do(func() { scopeErr = err })
			}
		})
	}
	wg.Wait()
	return scopeErr
}

func (s *Service) scanAndBuild(
	ctx context.Context,
	opts Options,
	startGen uint64,
	observedAtNs int64,
	normRoots []string,
	scanRoots []string,
	normRefRoots []string,
	normMG string,
	reg *RegistryFile,
	isOnlineOnly func(context.Context, string) (bool, error),
	dirsMutated *bool,
) (*Library, map[string]string, map[string]FileStamp, assembledMeta, map[string]publishedDirStamp, error) {
	if s.onScanAndBuildStart != nil {
		s.onScanAndBuildStart()
	}
	seenDirs := make(map[string]struct{})
	refDirs := make(map[string]FileStamp)
	var scannedDirs []scannedDirResult
	var rootDiagnostics []LibraryRootDiagnostic
	incomplete := false
	// Only the ordered walk updates diagnostics, including for parallel opens.
	childOpenFailure := func(path string, err error) error {
		if isResourceExhaustionErr(err) {
			return err
		}
		if errors.Is(err, os.ErrNotExist) || errors.Is(err, confined.ErrSymlink) || unreadableLostFound(ctx, path, err) {
			return nil
		}
		incomplete = true
		rootDiagnostics = append(rootDiagnostics, LibraryRootDiagnostic{Root: path, Reason: "unreadable"})
		s.cache.mu.Lock()
		delete(s.cache.dirs, path)
		s.cache.mu.Unlock()
		return nil
	}
	totalEntries := 0
	totalFiles := 0
	truncated := false
	var walkErr error

	type walkItem struct {
		path      string
		depth     int
		root      string
		inherited *SampleWorkspace
	}

	dirWorkers := opts.Workers
	if dirWorkers > 4 {
		dirWorkers = 4
	}
	if dirWorkers < 1 {
		dirWorkers = 1
	}

	var walkDir func(dirFD *os.File, item walkItem)
	walkDir = func(dirFD *os.File, item walkItem) {
		if ctx.Err() != nil {
			walkErr = ctx.Err()
			return
		}
		if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
			truncated = true
			return
		}
		dirID := PathID(item.path)
		if _, dup := seenDirs[dirID]; dup {
			return
		}
		seenDirs[dirID] = struct{}{}

		// Skip configured reference roots.
		for _, refRoot := range normRefRoots {
			if isPathWithinRoot(item.path, refRoot) {
				return
			}
		}

		dirMeta, err := confined.FileHandleMeta(dirFD)
		if err != nil || !dirMeta.IsDir {
			return
		}
		dirStamp := stampFromMeta(dirMeta)

		if IsReferenceFolder(dirFD, filepath.Base(item.path)) {
			refDirs[item.path] = dirStamp
			s.cache.mu.Lock()
			if s.cache.invalidationGen == startGen {
				s.cache.dirs[item.path] = &cachedDirEntry{
					Path:        item.path,
					Root:        item.root,
					Stamp:       dirStamp,
					IsRefFolder: true,
				}
				if dirsMutated != nil {
					*dirsMutated = true
				}
			}
			s.cache.mu.Unlock()
			return
		}

		// Try reusing cachedDirEntry when directory mtime/ctime and tracked files are unchanged
		// AND the remaining entry/file budget is enforced.
		var dirEntry *cachedDirEntry
		s.cache.mu.Lock()
		prev := s.cache.dirs[item.path]
		s.cache.mu.Unlock()

		reused := false
		if prev != nil && !prev.IsRefFolder && !prev.HitEntryLimit && !prev.RacilyClean && !prev.retryInspection() && sameDirStamp(prev.Stamp, dirStamp) &&
			s.validateSingleDir(ctx, dirFD, prev, opts.IsOnlineOnlyPath != nil, isOnlineOnly) {
			if totalEntries+prev.EntryCount <= opts.MaxEntries && totalFiles+len(prev.Files) <= opts.MaxFiles {
				s.cache.mu.Lock()
				s.cache.stats.DirCacheHits++
				s.cache.mu.Unlock()
				dirEntry = prev
				totalEntries += dirEntry.EntryCount
				totalFiles += len(dirEntry.Files)
				reused = true
			} else if totalEntries+prev.EntryCount <= opts.MaxEntries && totalFiles < opts.MaxFiles {
				// Entry budget fits, only file budget is tighter: slice a bounded copy without mutating prev.
				s.cache.mu.Lock()
				s.cache.stats.DirCacheHits++
				s.cache.mu.Unlock()
				remFiles := opts.MaxFiles - totalFiles
				sliced := *prev
				sliced.Files = append([]cachedFileEntry(nil), prev.Files[:remFiles]...)
				sliced.Subdirs = nil
				sliced.HitEntryLimit = true
				dirEntry = &sliced
				totalEntries += prev.EntryCount
				totalFiles += remFiles
				truncated = true
				reused = true
			}
		}

		if !reused {
			s.cache.mu.Lock()
			s.cache.stats.DirCacheMisses++
			s.cache.mu.Unlock()
			var dirTruncated bool
			var serr error
			dirEntry, dirTruncated, _, serr = s.scanSingleDir(
				ctx, dirFD, item.path, item.root, dirStamp, normMG, opts,
				&totalEntries, &totalFiles, isOnlineOnly,
			)
			if serr != nil {
				walkErr = serr
				return
			}
			if dirTruncated {
				truncated = true
			}
			if dirEntry.listingErr == nil && len(dirEntry.childStatFailures) == 0 && ctx.Err() == nil {
				s.cache.mu.Lock()
				if s.cache.invalidationGen == startGen {
					s.cache.dirs[item.path] = dirEntry
					if dirsMutated != nil {
						*dirsMutated = true
					}
				}
				s.cache.mu.Unlock()
			}
		}

		ws := dirEntry.Workspace
		if ws == nil {
			ws = item.inherited
		}

		// Compute lazy wgse-fp1 fingerprints ONLY for non-online files that the active workspace references.
		if ws != nil && ws.Valid {
			for i := range dirEntry.Files {
				if ctx.Err() != nil {
					walkErr = ctx.Err()
					return
				}
				f := &dirEntry.Files[i]
				if f.OnlineOnly || f.Fingerprint != "" {
					continue
				}
				key := ws.WorkspaceKey(f.Path)
				if !ws.HasFileEntries(key) {
					continue
				}
				if fp, ok := s.cache.getFingerprint(f.Path, f.Stamp); ok {
					f.Fingerprint = fp
					continue
				}
				fpObservedAtNs := s.observationNs()
				if fp, ferr := ComputeFingerprint(dirFD, f.Name); ferr == nil && fp != "" {
					f.Fingerprint = fp
					s.cache.putFingerprint(f.Path, f.Stamp, fp, fpObservedAtNs)
				}
			}
		}

		scannedDirs = append(scannedDirs, scannedDirResult{
			entry:     dirEntry,
			workspace: ws,
			root:      item.root,
		})

		// Parallelize top-level sibling subdirectories (e.g. per-person folders) with a bounded
		// worker pool (min(GOMAXPROCS, 4)), shared mutex-guarded entry/file budget, and immediate
		// per-sibling FD close so at most w <= 4 sibling FDs are open simultaneously, committing
		// results in exact deterministic order.
		remEntries := opts.MaxEntries - totalEntries
		remFiles := opts.MaxFiles - totalFiles
		if item.depth == 0 && dirWorkers > 1 && len(dirEntry.Subdirs) > 1 && item.depth < opts.MaxDepth &&
			remEntries >= 256 && remFiles >= 64 {
			type preparedSubdir struct {
				childPath       string
				dirStamp        FileStamp
				entry           *cachedDirEntry
				ws              *SampleWorkspace
				isRef           bool
				reused          bool
				dirTruncated    bool
				budgetExhausted bool
				openErr         error
				err             error
			}
			subs := dirEntry.Subdirs
			results := make([]preparedSubdir, len(subs))

			w := dirWorkers
			if w > len(subs) {
				w = len(subs)
			}
			perDirWorkers := opts.Workers / w
			if perDirWorkers < 1 {
				perDirWorkers = 1
			}

			var budgetMu sync.Mutex
			sharedEntries := totalEntries
			sharedFiles := totalFiles

			idxCh := make(chan int, len(subs))
			for i, sub := range subs {
				childPath := filepath.Join(item.path, sub)
				if _, dup := seenDirs[PathID(childPath)]; dup {
					continue
				}
				skipRef := false
				for _, refRoot := range normRefRoots {
					if isPathWithinRoot(childPath, refRoot) {
						skipRef = true
						break
					}
				}
				if skipRef {
					continue
				}
				results[i].childPath = childPath
				idxCh <- i
			}
			close(idxCh)

			processSibling := func(i int) {
				if ctx.Err() != nil {
					results[i].err = ctx.Err()
					return
				}
				budgetMu.Lock()
				availEntries := opts.MaxEntries - sharedEntries
				availFiles := opts.MaxFiles - sharedFiles
				budgetMu.Unlock()
				if availEntries <= 0 || availFiles <= 0 {
					results[i].budgetExhausted = true
					return
				}

				sub := subs[i]
				childPath := results[i].childPath
				childFD, oerr := s.openChildDir(dirFD, sub)
				if oerr != nil {
					results[i].openErr = oerr
					return
				}
				defer childFD.Close()

				childMeta, merr := confined.FileHandleMeta(childFD)
				if merr != nil || !childMeta.IsDir {
					return
				}
				cStamp := stampFromMeta(childMeta)
				results[i].dirStamp = cStamp
				if IsReferenceFolder(childFD, filepath.Base(childPath)) {
					results[i].isRef = true
					return
				}

				s.cache.mu.Lock()
				cPrev := s.cache.dirs[childPath]
				s.cache.mu.Unlock()
				if cPrev != nil && !cPrev.IsRefFolder && !cPrev.HitEntryLimit && !cPrev.RacilyClean && !cPrev.retryInspection() && sameDirStamp(cPrev.Stamp, cStamp) &&
					s.validateSingleDir(ctx, childFD, cPrev, opts.IsOnlineOnlyPath != nil, isOnlineOnly) {
					results[i].entry = cPrev
					results[i].reused = true
				} else {
					localOpts := opts
					localOpts.MaxEntries = availEntries
					localOpts.MaxFiles = availFiles
					localOpts.Workers = perDirWorkers
					localEntries := 0
					localFiles := 0
					cEntry, cTrunc, _, serr := s.scanSingleDir(
						ctx, childFD, childPath, item.root, cStamp, normMG, localOpts,
						&localEntries, &localFiles, isOnlineOnly,
					)
					if serr != nil {
						results[i].err = serr
						return
					}
					results[i].entry = cEntry
					results[i].dirTruncated = cTrunc
				}

				budgetMu.Lock()
				sharedEntries += results[i].entry.EntryCount
				sharedFiles += len(results[i].entry.Files)
				budgetMu.Unlock()

				cWS := results[i].entry.Workspace
				if cWS == nil {
					cWS = ws
				}
				results[i].ws = cWS
				if cWS != nil && cWS.Valid {
					for fi := range results[i].entry.Files {
						if ctx.Err() != nil {
							results[i].err = ctx.Err()
							return
						}
						f := &results[i].entry.Files[fi]
						if f.OnlineOnly || f.Fingerprint != "" {
							continue
						}
						key := cWS.WorkspaceKey(f.Path)
						if !cWS.HasFileEntries(key) {
							continue
						}
						if fp, ok := s.cache.getFingerprint(f.Path, f.Stamp); ok {
							f.Fingerprint = fp
							continue
						}
						fpObservedAtNs := s.observationNs()
						if fp, ferr := ComputeFingerprint(childFD, f.Name); ferr == nil && fp != "" {
							f.Fingerprint = fp
							s.cache.putFingerprint(f.Path, f.Stamp, fp, fpObservedAtNs)
						}
					}
				}
			}

			walkErr = runScanWorkers(w, func() error {
				for i := range idxCh {
					processSibling(i)
				}
				return nil
			})
			if walkErr != nil {
				return
			}

			for i := range results {
				res := &results[i]
				if ctx.Err() != nil {
					walkErr = ctx.Err()
					return
				}
				if res.err != nil {
					walkErr = res.err
					return
				}
				if res.openErr != nil {
					if walkErr = childOpenFailure(res.childPath, res.openErr); walkErr != nil {
						return
					}
					continue
				}
				if res.childPath == "" {
					continue
				}
				if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
					truncated = true
					break
				}
				if res.budgetExhausted {
					// Earlier siblings may have stayed below cap; scan serially for exact remaining budget.
					childFD, oerr := s.openChildDir(dirFD, subs[i])
					if oerr != nil {
						if walkErr = childOpenFailure(res.childPath, oerr); walkErr != nil {
							return
						}
						continue
					}
					walkDir(childFD, walkItem{
						path:      res.childPath,
						depth:     item.depth + 1,
						root:      item.root,
						inherited: ws,
					})
					_ = childFD.Close()
					if walkErr != nil {
						return
					}
					continue
				}
				if res.isRef {
					seenDirs[PathID(res.childPath)] = struct{}{}
					refDirs[res.childPath] = res.dirStamp
					s.cache.mu.Lock()
					if s.cache.invalidationGen == startGen {
						s.cache.dirs[res.childPath] = &cachedDirEntry{
							Path:        res.childPath,
							Root:        item.root,
							Stamp:       res.dirStamp,
							IsRefFolder: true,
						}
						if dirsMutated != nil {
							*dirsMutated = true
						}
					}
					s.cache.mu.Unlock()
					continue
				}
				if res.entry == nil {
					continue
				}

				// Accept a parallel pre-scanned sibling ONLY when it completed without budget
				// truncation and fits wholly within the exact ordered remaining allowance.
				// Any sibling that hit truncation under concurrent budget depletion or would
				// cross the ordered remaining allowance is rescanned sequentially below so
				// inventory at MaxEntries/MaxFiles is 100% deterministic across schedules.
				if !res.dirTruncated && !res.entry.HitEntryLimit &&
					totalEntries+res.entry.EntryCount <= opts.MaxEntries &&
					totalFiles+len(res.entry.Files) <= opts.MaxFiles {
					seenDirs[PathID(res.childPath)] = struct{}{}
					s.cache.mu.Lock()
					if res.reused {
						s.cache.stats.DirCacheHits++
					} else {
						s.cache.stats.DirCacheMisses++
						if res.entry.listingErr == nil && len(res.entry.childStatFailures) == 0 && ctx.Err() == nil && s.cache.invalidationGen == startGen {
							s.cache.dirs[res.childPath] = res.entry
							if dirsMutated != nil {
								*dirsMutated = true
							}
						}
					}
					s.cache.mu.Unlock()
					totalEntries += res.entry.EntryCount
					totalFiles += len(res.entry.Files)
					if res.dirTruncated {
						truncated = true
					}
					scannedDirs = append(scannedDirs, scannedDirResult{
						entry:     res.entry,
						workspace: res.ws,
						root:      item.root,
					})
					if len(res.entry.Subdirs) > 0 {
						childFD, oerr := s.openChildDir(dirFD, subs[i])
						if oerr != nil {
							if walkErr = childOpenFailure(res.childPath, oerr); walkErr != nil {
								return
							}
							continue
						}
						for _, grandSub := range res.entry.Subdirs {
							if ctx.Err() != nil {
								_ = childFD.Close()
								walkErr = ctx.Err()
								return
							}
							if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
								truncated = true
								break
							}
							if item.depth+1 >= opts.MaxDepth {
								truncated = true
								continue
							}
							grandFD, gerr := s.openChildDir(childFD, grandSub)
							if gerr != nil {
								if walkErr = childOpenFailure(filepath.Join(res.childPath, grandSub), gerr); walkErr != nil {
									_ = childFD.Close()
									return
								}
								continue
							}
							walkDir(grandFD, walkItem{
								path:      filepath.Join(res.childPath, grandSub),
								depth:     item.depth + 2,
								root:      item.root,
								inherited: res.ws,
							})
							_ = grandFD.Close()
							if walkErr != nil {
								_ = childFD.Close()
								return
							}
						}
						_ = childFD.Close()
					}
				} else {
					// Remaining budget is tight for this sibling; scan serially for exact truncation boundary.
					childFD, oerr := s.openChildDir(dirFD, subs[i])
					if oerr != nil {
						if walkErr = childOpenFailure(res.childPath, oerr); walkErr != nil {
							return
						}
						continue
					}
					walkDir(childFD, walkItem{
						path:      res.childPath,
						depth:     item.depth + 1,
						root:      item.root,
						inherited: ws,
					})
					_ = childFD.Close()
					if walkErr != nil {
						return
					}
				}
			}
			return
		}

		// Recurse into visible non-symlink subdirectories.
		for _, sub := range dirEntry.Subdirs {
			if ctx.Err() != nil {
				walkErr = ctx.Err()
				return
			}
			if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
				truncated = true
				break
			}
			if item.depth >= opts.MaxDepth {
				truncated = true
				continue
			}
			childFD, err := s.openChildDir(dirFD, sub)
			if err != nil {
				if walkErr = childOpenFailure(filepath.Join(item.path, sub), err); walkErr != nil {
					return
				}
				continue
			}
			walkDir(childFD, walkItem{
				path:      filepath.Join(item.path, sub),
				depth:     item.depth + 1,
				root:      item.root,
				inherited: ws,
			})
			_ = childFD.Close()
			if walkErr != nil {
				return
			}
		}
	}

	scopeErr := dataless.WithoutMaterialization(func() error {
		for _, root := range scanRoots {
			if ctx.Err() != nil {
				walkErr = ctx.Err()
				return nil
			}
			rootFD, err := confined.OpenDirNoFollow(root)
			if err != nil {
				if unreadableLostFound(ctx, root, err) {
					continue
				}
				diagnostic := diagnoseRootFailure(configuredRootName(opts, root), err)
				if diagnostic.Reason == "unreadable" {
					incomplete = true
				}
				if diagnostic.Reason != "missing" || !uncreatedMyGenomesRoot(root, normMG, opts.WorkspaceDir) {
					rootDiagnostics = append(rootDiagnostics, diagnostic)
				}
				continue
			}
			walkDir(rootFD, walkItem{
				path:  root,
				depth: 0,
				root:  root,
			})
			_ = rootFD.Close()
			if walkErr != nil {
				return nil
			}
		}
		return nil
	})

	if walkErr != nil {
		return nil, nil, nil, assembledMeta{}, nil, walkErr
	}
	if scopeErr != nil {
		return nil, nil, nil, assembledMeta{}, nil, scopeErr
	}
	if err := ctx.Err(); err != nil {
		return nil, nil, nil, assembledMeta{}, nil, err
	}

	normBrowseRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))
	lib, locs, stamps, meta, err := s.assembleLibrary(ctx, scannedDirs, normRoots, normBrowseRoots, scanRoots, normMG, opts, totalEntries, totalFiles, opts.RegistryPath, reg, truncated, opts.IsOnlineOnlyPath != nil, isOnlineOnly)
	if err != nil {
		return nil, nil, nil, assembledMeta{}, nil, err
	}
	// Transient failures must not be reused. Stable stat denials can be published
	// with their warnings because every reuse rechecks the denied names.
	for _, sd := range scannedDirs {
		for _, failure := range sd.entry.childStatFailures {
			incomplete = incomplete || !errors.Is(failure.Err, os.ErrPermission)
			folder := sd.entry.Path
			if failure.IsDir {
				folder = filepath.Join(folder, failure.Name)
			}
			rootDiagnostics = append(rootDiagnostics, LibraryRootDiagnostic{Root: folder, Reason: "unreadable"})
		}
		if err := sd.entry.listingErr; err != nil && !unreadableLostFound(ctx, sd.entry.Path, err) {
			incomplete = true
			if !errors.Is(err, os.ErrNotExist) {
				rootDiagnostics = append(rootDiagnostics, LibraryRootDiagnostic{Root: sd.entry.Path, Reason: "unreadable"})
			}
		}
	}
	for _, dep := range meta.externalDeps {
		if dep.ProbeErr != nil {
			path := dep.Path
			if dep.IsAlias {
				path = filepath.Join(dep.AliasRoot, filepath.FromSlash(dep.AliasRel))
			}
			deniedInScan := false
			if errors.Is(dep.ProbeErr, os.ErrPermission) {
				for _, sd := range scannedDirs {
					if sd.entry.Path == filepath.Dir(path) && slices.Contains(sd.entry.deniedStatNames, filepath.Base(path)) {
						deniedInScan = true
						break
					}
				}
			}
			if deniedInScan {
				continue
			}
			if err := childOpenFailure(filepath.Dir(path), dep.ProbeErr); err != nil {
				return nil, nil, nil, assembledMeta{}, nil, err
			}
		}
	}
	seenDiagnostics := make(map[[2]string]bool)
	for _, diagnostic := range rootDiagnostics {
		key := [2]string{normalizeConfiguredPath(diagnostic.Root), diagnostic.Reason}
		if !seenDiagnostics[key] {
			lib.RootDiagnostics = append(lib.RootDiagnostics, diagnostic)
			seenDiagnostics[key] = true
		}
	}
	if incomplete {
		return lib, locs, stamps, meta, nil, nil
	}
	pubDirs := make(map[string]publishedDirStamp, len(scannedDirs)+len(refDirs))
	for refPath, refStamp := range refDirs {
		pubDirs[refPath] = publishedDirStamp{
			Path:        refPath,
			Stamp:       refStamp,
			IsRefFolder: true,
			RacilyClean: stampRacilyClean(refStamp, observedAtNs),
		}
	}
	for _, sd := range scannedDirs {
		if sd.entry == nil || sd.entry.listingErr != nil {
			continue
		}
		files := make([]publishedFileStamp, len(sd.entry.Files))
		for i, f := range sd.entry.Files {
			files[i] = publishedFileStamp{
				Name:       f.Name,
				Path:       f.Path,
				Stamp:      f.Stamp,
				OnlineOnly: f.OnlineOnly,
			}
		}
		var indexCopy map[string]FileStamp
		if len(sd.entry.IndexFiles) > 0 {
			indexCopy = make(map[string]FileStamp, len(sd.entry.IndexFiles))
			for k, v := range sd.entry.IndexFiles {
				indexCopy[k] = v
			}
		}
		var rejCopy map[string]FileStamp
		if len(sd.entry.RejectedCandidates) > 0 {
			rejCopy = make(map[string]FileStamp, len(sd.entry.RejectedCandidates))
			for k, v := range sd.entry.RejectedCandidates {
				rejCopy[k] = v
			}
		}
		pubDirs[sd.entry.Path] = publishedDirStamp{
			DeniedStatNames:    append([]string(nil), sd.entry.deniedStatNames...),
			Path:               sd.entry.Path,
			Stamp:              sd.entry.Stamp,
			Subdirs:            append([]string(nil), sd.entry.Subdirs...),
			Files:              files,
			PhotoCandidates:    append([]cachedPhotoCandidate(nil), sd.entry.PhotoCandidates...),
			IndexFiles:         indexCopy,
			RejectedCandidates: rejCopy,
			HasWorkspace:       sd.entry.HasWorkspace,
			WorkspaceStamp:     sd.entry.WorkspaceStamp,
			WorkspaceOnline:    sd.entry.Workspace != nil && sd.entry.Workspace.OnlineOnly,
			HasCatalog:         sd.entry.HasCatalog,
			CatalogStamp:       sd.entry.CatalogStamp,
			CatalogOnline:      sd.entry.Catalog.OnlineOnly,
			HitEntryLimit:      sd.entry.HitEntryLimit,
			IsRefFolder:        sd.entry.IsRefFolder,
			RacilyClean:        sd.entry.RacilyClean,
			RetryInspection:    sd.entry.retryInspection(),
		}
	}
	return lib, locs, stamps, meta, pubDirs, nil
}

type assembledMeta struct {
	checksIncomplete     bool
	allOverlays          []*MyGenomesEntry
	catalogByFolder      map[string]*MyGenomesEntry
	unreadableCatalogs   map[string]bool // folder -> onlineOnly
	workspaceStamps      map[string]*FileStamp
	personFolders        map[string][2]string
	visOnlyIDs           map[string]struct{}
	unlistedOwners       map[string]string
	prot                 *catalogProtectionIndex
	provenanceIncomplete bool
	provenanceOnlineOnly bool
	externalDeps         []externalDepCheck
}

type mutationInventory struct {
	removalLocks         removalLocks
	removalInputs        removalInputs
	verifiedReadStamps   map[string]FileStamp
	opts                 Options
	normRoots            []string
	scanRoots            []string
	normRefRoots         []string
	normMG               string
	isOnlineOnly         func(context.Context, string) (bool, error)
	reg                  *RegistryFile
	regStamp             *FileStamp
	regLoadedRevision    string
	ownershipTransferred bool
	catalogWrites        []catalogWrite
	lib                  *Library
	locations            map[string]string
	stamps               map[string]FileStamp
	allOverlays          []*MyGenomesEntry
	catalogByFolder      map[string]*MyGenomesEntry
	unreadableCatalogs   map[string]bool
	workspaceStamps      map[string]*FileStamp
	personFolders        map[string][2]string
	visOnlyIDs           map[string]struct{}
	unlistedOwners       map[string]string
	prot                 *catalogProtectionIndex
	provenanceIncomplete bool
	provenanceOnlineOnly bool
}

// scanForMutationLocked performs a fresh confined inventory while s.policyMu.RLock()
// and s.scanMu.Lock() are held.
func (s *Service) scanForMutationLocked(ctx context.Context) (*mutationInventory, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	opts, startGen := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	normRoots := normalizeConfiguredRoots(opts.AllowedRoots)
	normRefRoots := normalizeConfiguredRoots(opts.ReferenceRoots)
	normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
	scanRoots := inventoryScanRoots(normRoots, normMG, opts.AllowedRootsAccessOnly)

	regRes := ReadRegistryFile(ctx, opts.RegistryPath, isOnlineOnly)
	switch regRes.Status {
	case RegistryOnlineOnly:
		return nil, errOnlineOnly("library.json is online-only; make it available offline first.")
	case RegistryUnreadable:
		if errors.Is(regRes.Err, confined.ErrSymlink) || errors.Is(regRes.Err, confined.ErrNotRegular) {
			return nil, errPathNotAllowed("Refusing to access library.json through a symbolic link or non-regular file.")
		}
		return nil, errConflict("Could not read library.json.")
	}
	reg := regRes.File
	if reg == nil {
		reg = &RegistryFile{
			Assignments: map[string]RegistryAssignment{},
			People:      map[string]RegistryPerson{},
			Visibility:  map[string]RegistryVisEntry{},
			Origins:     map[string]Origin{},
		}
	}
	var regStampCopy *FileStamp
	if regRes.Stamp != nil {
		st := *regRes.Stamp
		regStampCopy = &st
	}
	regLoadedRev := reg.Revision

	// Walk fresh without relying on potentially stale directory snapshots.
	if ierr := s.invalidateCacheDurable(); ierr != nil {
		return nil, ierr
	}
	_, startGen = s.snapshotConfigWithGen()

	scannedDirs, truncated, walkProvIncomplete, err := s.walkAllowedRoots(ctx, opts, startGen, scanRoots, normRefRoots, normMG, isOnlineOnly)
	if err != nil {
		return nil, err
	}
	mutEntries, mutFiles := 0, 0
	for _, sd := range scannedDirs {
		if sd.entry != nil {
			mutEntries += sd.entry.EntryCount
			mutFiles += len(sd.entry.Files)
		}
	}
	normBrowseRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))
	lib, locs, stamps, meta, err := s.assembleLibrary(ctx, scannedDirs, normRoots, normBrowseRoots, scanRoots, normMG, opts, mutEntries, mutFiles, opts.RegistryPath, reg, truncated, opts.IsOnlineOnlyPath != nil, isOnlineOnly)
	if err != nil {
		return nil, err
	}
	return &mutationInventory{
		opts:                 opts,
		normRoots:            normRoots,
		scanRoots:            scanRoots,
		normRefRoots:         normRefRoots,
		normMG:               normMG,
		isOnlineOnly:         isOnlineOnly,
		reg:                  reg,
		regStamp:             regStampCopy,
		regLoadedRevision:    regLoadedRev,
		lib:                  lib,
		locations:            locs,
		stamps:               stamps,
		allOverlays:          meta.allOverlays,
		catalogByFolder:      meta.catalogByFolder,
		unreadableCatalogs:   meta.unreadableCatalogs,
		workspaceStamps:      meta.workspaceStamps,
		personFolders:        meta.personFolders,
		visOnlyIDs:           meta.visOnlyIDs,
		unlistedOwners:       meta.unlistedOwners,
		prot:                 meta.prot,
		provenanceIncomplete: meta.provenanceIncomplete || walkProvIncomplete,
		provenanceOnlineOnly: meta.provenanceOnlineOnly,
	}, nil
}

func (s *Service) walkAllowedRoots(
	ctx context.Context,
	opts Options,
	startGen uint64,
	scanRoots, normRefRoots []string,
	normMG string,
	isOnlineOnly func(context.Context, string) (bool, error),
) ([]scannedDirResult, bool, bool, error) {
	seenDirs := make(map[string]struct{})
	var scannedDirs []scannedDirResult
	totalEntries := 0
	totalFiles := 0
	truncated := false
	provenanceIncomplete := false
	var walkErr error

	type walkItem struct {
		path      string
		depth     int
		root      string
		inherited *SampleWorkspace
	}

	var walkDir func(dirFD *os.File, item walkItem)
	walkDir = func(dirFD *os.File, item walkItem) {
		if walkErr != nil || ctx.Err() != nil {
			if walkErr == nil {
				walkErr = ctx.Err()
			}
			return
		}
		if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
			truncated = true
			return
		}
		dirID := PathID(item.path)
		if _, dup := seenDirs[dirID]; dup {
			return
		}
		seenDirs[dirID] = struct{}{}

		for _, refRoot := range normRefRoots {
			if isPathWithinRoot(item.path, refRoot) {
				return
			}
		}

		dirMeta, err := confined.FileHandleMeta(dirFD)
		if err != nil || !dirMeta.IsDir {
			provenanceIncomplete = true
			return
		}
		dirStamp := stampFromMeta(dirMeta)

		if IsReferenceFolder(dirFD, filepath.Base(item.path)) {
			return
		}

		dirEntry, dirTruncated, dirProvIncomplete, serr := s.scanSingleDir(
			ctx, dirFD, item.path, item.root, dirStamp, normMG, opts,
			&totalEntries, &totalFiles, isOnlineOnly,
		)
		if serr != nil {
			walkErr = serr
			return
		}
		if dirTruncated {
			truncated = true
		}
		if dirProvIncomplete {
			provenanceIncomplete = true
		}

		ws := dirEntry.Workspace
		if ws == nil {
			ws = item.inherited
		}
		if ws != nil && ws.Valid {
			for i := range dirEntry.Files {
				if ctx.Err() != nil {
					walkErr = ctx.Err()
					return
				}
				f := &dirEntry.Files[i]
				if f.OnlineOnly || f.Fingerprint != "" {
					continue
				}
				key := ws.WorkspaceKey(f.Path)
				if !ws.HasFileEntries(key) {
					continue
				}
				if fp, ok := s.cache.getFingerprint(f.Path, f.Stamp); ok {
					f.Fingerprint = fp
					continue
				}
				fpObservedAtNs := s.observationNs()
				if fp, ferr := ComputeFingerprint(dirFD, f.Name); ferr == nil && fp != "" {
					f.Fingerprint = fp
					s.cache.putFingerprint(f.Path, f.Stamp, fp, fpObservedAtNs)
				}
			}
		}

		scannedDirs = append(scannedDirs, scannedDirResult{
			entry:     dirEntry,
			workspace: ws,
			root:      item.root,
		})

		for _, sub := range dirEntry.Subdirs {
			if ctx.Err() != nil {
				walkErr = ctx.Err()
				return
			}
			if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
				truncated = true
				break
			}
			if item.depth >= opts.MaxDepth {
				truncated = true
				continue
			}
			childFD, err := s.openChildDir(dirFD, sub)
			if err != nil {
				if isResourceExhaustionErr(err) {
					walkErr = err
					return
				}
				// An inaccessible directory may hold a genome-config.toml marking a file lab.
				if !errors.Is(err, os.ErrNotExist) {
					provenanceIncomplete = true
				}
				continue
			}
			walkDir(childFD, walkItem{
				path:      filepath.Join(item.path, sub),
				depth:     item.depth + 1,
				root:      item.root,
				inherited: ws,
			})
			_ = childFD.Close()
			if walkErr != nil {
				return
			}
		}
	}

	scopeErr := dataless.WithoutMaterialization(func() error {
		// Explicitly verify MyGenomesRoot accessibility even when nested inside AllowedRoots
		// (e.g. a symlinked or unreadable MyGenomesRoot would otherwise be skipped during walk).
		if normMG != "" {
			if mgFD, merr := confined.OpenDirNoFollow(normMG); merr != nil {
				if !errors.Is(merr, os.ErrNotExist) {
					provenanceIncomplete = true
				}
			} else {
				_ = mgFD.Close()
			}
		}
		for _, root := range scanRoots {
			if ctx.Err() != nil {
				walkErr = ctx.Err()
				return nil
			}
			rootFD, err := confined.OpenDirNoFollow(root)
			if err != nil {
				if !errors.Is(err, os.ErrNotExist) {
					provenanceIncomplete = true
				}
				continue
			}
			walkDir(rootFD, walkItem{
				path:  root,
				depth: 0,
				root:  root,
			})
			_ = rootFD.Close()
			if walkErr != nil {
				return nil
			}
		}
		return nil
	})
	_ = startGen
	if walkErr != nil {
		return nil, false, false, walkErr
	}
	return scannedDirs, truncated, provenanceIncomplete, scopeErr
}

func (s *Service) validatePublishedDir(
	ctx context.Context,
	dirFD *os.File,
	entry publishedDirStamp,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	if !validateDeniedStats(dirFD, entry.DeniedStatNames) {
		return false
	}
	if slices.Contains(entry.DeniedStatNames, GenomeConfigFileName) {
		// Already rechecked with the other denied metadata probes.
	} else if entry.HasCatalog {
		meta, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != entry.CatalogStamp {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, GenomeConfigFileName)); oerr != nil || o {
				online = true
			}
		}
		if online != entry.CatalogOnline {
			return false
		}
	} else {
		if _, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName); !errors.Is(err, os.ErrNotExist) {
			return false
		}
	}
	if slices.Contains(entry.DeniedStatNames, WorkspaceFileName) {
		// Already rechecked with the other denied metadata probes.
	} else if entry.HasWorkspace {
		meta, err := confined.StatChildNoFollow(dirFD, WorkspaceFileName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != entry.WorkspaceStamp {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, WorkspaceFileName)); oerr != nil || o {
				online = true
			}
		}
		if online != entry.WorkspaceOnline {
			return false
		}
	} else {
		if _, err := confined.StatChildNoFollow(dirFD, WorkspaceFileName); !errors.Is(err, os.ErrNotExist) {
			return false
		}
	}
	for _, f := range entry.Files {
		meta, err := confined.StatChildNoFollow(dirFD, f.Name)
		if err != nil || meta.IsSymlink || !meta.IsRegular {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, f.Path); oerr != nil || o {
				online = true
			}
		}
		if stampFromMeta(meta) != f.Stamp || online != f.OnlineOnly {
			return false
		}
	}
	for rejName, rejStamp := range entry.RejectedCandidates {
		meta, err := confined.StatChildNoFollow(dirFD, rejName)
		if err != nil || meta.IsSymlink || !meta.IsRegular {
			return false
		}
		if stampFromMeta(meta) != rejStamp {
			return false
		}
		if meta.IsOnlineOnly {
			return false
		}
		if customOnlineHook || runtime.GOOS == "windows" {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, rejName)); oerr != nil || o {
				return false
			}
		}
	}
	for idxName, idxStamp := range entry.IndexFiles {
		meta, err := confined.StatChildNoFollow(dirFD, idxName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != idxStamp {
			return false
		}
	}
	for _, pc := range entry.PhotoCandidates {
		meta, err := confined.StatChildNoFollow(dirFD, pc.Name)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != pc.Stamp {
			return false
		}
	}
	return true
}

func (s *Service) validateSingleDir(
	ctx context.Context,
	dirFD *os.File,
	entry *cachedDirEntry,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	if entry.HasCatalog {
		meta, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != entry.CatalogStamp {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, GenomeConfigFileName)); oerr != nil || o {
				online = true
			}
		}
		if online != entry.Catalog.OnlineOnly {
			return false
		}
	}
	if entry.HasWorkspace {
		meta, err := confined.StatChildNoFollow(dirFD, WorkspaceFileName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != entry.WorkspaceStamp {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, WorkspaceFileName)); oerr != nil || o {
				online = true
			}
		}
		wsOnline := entry.Workspace != nil && entry.Workspace.OnlineOnly
		if online != wsOnline {
			return false
		}
	}
	for _, f := range entry.Files {
		meta, err := confined.StatChildNoFollow(dirFD, f.Name)
		if err != nil || meta.IsSymlink || !meta.IsRegular {
			return false
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, f.Path); oerr != nil || o {
				online = true
			}
		}
		if stampFromMeta(meta) != f.Stamp || online != f.OnlineOnly {
			return false
		}
	}
	// Validate rejected content-dependent candidates so in-place edits (e.g. .txt -> microarray)
	// invalidate the cache even when the parent directory's mtime does not change.
	for rejName, rejStamp := range entry.RejectedCandidates {
		meta, err := confined.StatChildNoFollow(dirFD, rejName)
		if err != nil || meta.IsSymlink || !meta.IsRegular {
			return false
		}
		if stampFromMeta(meta) != rejStamp {
			return false
		}
		if meta.IsOnlineOnly {
			return false
		}
		if customOnlineHook || runtime.GOOS == "windows" {
			if o, oerr := isOnlineOnly(ctx, filepath.Join(entry.Path, rejName)); oerr != nil || o {
				return false
			}
		}
	}
	for idxName, idxStamp := range entry.IndexFiles {
		meta, err := confined.StatChildNoFollow(dirFD, idxName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != idxStamp {
			return false
		}
	}
	for _, pc := range entry.PhotoCandidates {
		meta, err := confined.StatChildNoFollow(dirFD, pc.Name)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != pc.Stamp {
			return false
		}
	}
	return true
}

type fileWorkItem struct {
	name         string
	path         string
	meta         confined.FileMeta
	stamp        FileStamp
	onlineOnly   bool
	suffixKind   FileKind
	needsContent bool
}

func (s *Service) scanSingleDir(
	ctx context.Context,
	dirFD *os.File,
	dirPath, rootPath string,
	dirStamp FileStamp,
	normMG string,
	opts Options,
	totalEntries, totalFiles *int,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*cachedDirEntry, bool, bool, error) {
	// Taken before the catalog, workspace and listing reads so a write after any of them
	// lands at or after this time.
	observedAtNs := s.observationNs()
	entry := &cachedDirEntry{
		Path:               dirPath,
		Root:               rootPath,
		Stamp:              dirStamp,
		IndexFiles:         make(map[string]FileStamp),
		RejectedCandidates: make(map[string]FileStamp),
	}

	if err := ctx.Err(); err != nil {
		return nil, false, false, err
	}

	// Probe known metadata filenames independently of directory listing order or entry/file budgets
	// so truncated listings never miss genome-config.toml hidden/excluded/removed records.
	catRes, catStamp := ReadGenomeConfigConfined(ctx, dirFD, dirPath, isOnlineOnly)
	if catStamp != nil {
		entry.HasCatalog = true
		entry.CatalogStamp = *catStamp
		entry.Catalog = catRes
	}
	if err := ctx.Err(); err != nil {
		return nil, false, false, err
	}
	inMG := normMG != "" && dirPath != normMG && isPathWithinRoot(dirPath, normMG)
	ws, wsStamp := ReadSampleWorkspaceConfined(ctx, dirFD, dirPath, entry.HasCatalog, inMG, isOnlineOnly)
	if wsStamp != nil {
		entry.HasWorkspace = true
		entry.WorkspaceStamp = *wsStamp
		entry.Workspace = ws
	}
	if err := ctx.Err(); err != nil {
		return nil, false, false, err
	}

	// A non-searchable directory can deny even probes of absent metadata files.
	// Remember these separately so stable permission errors can be revalidated.
	for _, name := range []string{GenomeConfigFileName, WorkspaceFileName} {
		if _, err := confined.StatChildNoFollow(dirFD, name); errors.Is(err, os.ErrPermission) {
			entry.deniedStatNames = append(entry.deniedStatNames, name)
		} else if isResourceExhaustionErr(err) {
			return nil, false, false, err
		}
	}

	// Enumerate directory in bounded batches up to remainingEntries + 1 so large directories
	// never trigger unbounded ReadDir(-1) work or memory allocation.
	remainingEntries := opts.MaxEntries - *totalEntries
	if remainingEntries <= 0 {
		entry.HitEntryLimit = true
		entry.RacilyClean = entry.hasRacilyCleanStamp(observedAtNs)
		return entry, true, false, nil
	}

	readCap := remainingEntries + 1
	var rawEntries []os.DirEntry
	dirTruncated := false
	dirProvIncomplete := false
	for len(rawEntries) < readCap {
		if err := ctx.Err(); err != nil {
			return nil, false, false, err
		}
		batch := readCap - len(rawEntries)
		if batch > readDirBatchSize {
			batch = readDirBatchSize
		}
		chunk, rerr := s.readDir(dirFD, batch)
		if len(chunk) > 0 {
			rawEntries = append(rawEntries, chunk...)
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			// Discard all batches, retaining separately read provenance for a folder
			// that still exists. A vanished folder has no metadata to contribute.
			missing := errors.Is(rerr, os.ErrNotExist)
			if missing {
				entry = &cachedDirEntry{Path: dirPath, Root: rootPath}
			}
			entry.listingErr = rerr
			s.cache.mu.Lock()
			delete(s.cache.dirs, dirPath)
			s.cache.mu.Unlock()
			return entry, false, !missing, nil
		}
		if len(chunk) == 0 {
			break
		}
	}

	if len(rawEntries) > remainingEntries {
		dirTruncated = true
		entry.HitEntryLimit = true
		rawEntries = rawEntries[:remainingEntries]
	}

	sort.Slice(rawEntries, func(i, j int) bool {
		return rawEntries[i].Name() < rawEntries[j].Name()
	})

	var workItems []fileWorkItem
	parentName := filepath.Base(dirPath)

	for _, de := range rawEntries {
		if err := ctx.Err(); err != nil {
			return nil, false, false, err
		}
		name := de.Name()
		*totalEntries++
		entry.EntryCount++
		if *totalEntries > opts.MaxEntries || *totalFiles >= opts.MaxFiles {
			dirTruncated = true
			entry.HitEntryLimit = true
			break
		}

		if name == GenomeConfigFileName || name == WorkspaceFileName {
			continue
		}
		if !IsVisibleName(name) || driveSystemEntry(dirPath, name) {
			continue
		}

		// Inspect entry strictly via handle-relative no-follow metadata lookup.
		meta, serr := confined.StatChildNoFollow(dirFD, name)
		if serr != nil {
			if isResourceExhaustionErr(serr) {
				return nil, false, false, serr
			}
			if !errors.Is(serr, os.ErrNotExist) {
				dirProvIncomplete = true
			}
			kind, content := ClassifyBySuffix(name)
			irrelevantFile := de.Type().IsRegular() && kind == "" && !content && !isAllowedPhotoFilename(name) && !isIndexSidecarName(name)
			if retrySavedProbe(serr) && !irrelevantFile {
				entry.childStatFailures = append(entry.childStatFailures, childStatFailure{Name: name, IsDir: de.IsDir(), Err: serr})
				if errors.Is(serr, os.ErrPermission) {
					entry.deniedStatNames = append(entry.deniedStatNames, name)
				}
				s.cache.mu.Lock()
				delete(s.cache.dirs, dirPath)
				s.cache.mu.Unlock()
			}
			continue
		}
		if meta.IsSymlink {
			continue
		}
		if meta.IsDir {
			entry.Subdirs = append(entry.Subdirs, name)
			continue
		}
		if !meta.IsRegular {
			continue
		}

		fullPath := filepath.Join(dirPath, name)
		onlineOnly := meta.IsOnlineOnly
		if !onlineOnly {
			if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil {
				if ctx.Err() != nil {
					return nil, false, false, ctx.Err()
				}
				onlineOnly = true
			} else if o {
				onlineOnly = true
			}
		}

		stamp := stampFromMeta(meta)
		if isAllowedPhotoFilename(name) {
			entry.PhotoCandidates = append(entry.PhotoCandidates, cachedPhotoCandidate{
				Name:  name,
				Stamp: stamp,
			})
		}
		if isIndexSidecarName(name) {
			entry.IndexFiles[name] = stamp
			continue
		}

		suffixKind, needsContent := ClassifyBySuffix(name)
		if suffixKind == "" && !needsContent {
			continue
		}

		workItems = append(workItems, fileWorkItem{
			name:         name,
			path:         fullPath,
			meta:         meta,
			stamp:        stamp,
			onlineOnly:   onlineOnly,
			suffixKind:   suffixKind,
			needsContent: needsContent,
		})
	}

	// Inspect candidates in bounded waves capped by the remaining MaxFiles budget so cold
	// header parsing never overshoots MaxFiles.
	cursor := 0
	for cursor < len(workItems) {
		if err := ctx.Err(); err != nil {
			return nil, false, false, err
		}
		remainingFiles := opts.MaxFiles - *totalFiles
		if remainingFiles <= 0 {
			dirTruncated = true
			entry.HitEntryLimit = true
			break
		}

		waveEnd := cursor + remainingFiles
		if waveEnd > len(workItems) {
			waveEnd = len(workItems)
		}
		wave := workItems[cursor:waveEnd]
		cursor = waveEnd

		results := make([]inspectedFile, len(wave))
		validMask := make([]bool, len(wave))
		var toInspect []int

		for i, wi := range wave {
			if wi.onlineOnly {
				// Online-only: NEVER open or materialize! Classify strictly from suffix + stat.
				results[i] = inspectedFile{
					Kind:       onlineOnlyKind(wi.suffixKind, wi.needsContent),
					OnlineOnly: true,
				}
				validMask[i] = true
				continue
			}
			if cachedInfo, ok := s.cache.getHeader(wi.path, wi.stamp); ok {
				results[i] = cachedInfo
				validMask[i] = cachedInfo.Kind != "" && !cachedInfo.HeaderOnlySkipped
				continue
			}
			toInspect = append(toInspect, i)
		}

		if len(toInspect) > 0 {
			workers := opts.Workers
			if workers > len(toInspect) {
				workers = len(toInspect)
			}
			if workers <= 1 {
				for _, idx := range toInspect {
					if err := ctx.Err(); err != nil {
						return nil, false, false, err
					}
					wi := wave[idx]
					info, ierr := s.inspectFile(dirFD, parentName, wi.name, wi.meta, wi.suffixKind, wi.needsContent)
					if ierr != nil {
						results[idx].RetryInspection = true
						continue
					}
					s.cache.putHeader(wi.path, wi.stamp, info, observedAtNs)
					results[idx] = info
					validMask[idx] = info.Kind != "" && !info.HeaderOnlySkipped
				}
			} else {
				jobsCh := make(chan int, len(toInspect))
				for _, idx := range toInspect {
					jobsCh <- idx
				}
				close(jobsCh)

				err := runScanWorkers(workers, func() error {
					for idx := range jobsCh {
						if ctx.Err() != nil {

							return nil
						}
						wi := wave[idx]
						info, ierr := s.inspectFile(dirFD, parentName, wi.name, wi.meta, wi.suffixKind, wi.needsContent)
						if ierr != nil {
							results[idx].RetryInspection = true
							continue
						}
						s.cache.putHeader(wi.path, wi.stamp, info, observedAtNs)
						results[idx] = info
						validMask[idx] = info.Kind != "" && !info.HeaderOnlySkipped
					}
					return nil
				})
				if err != nil {
					return nil, false, false, err
				}
				if err := ctx.Err(); err != nil {
					return nil, false, false, err
				}
			}
		}

		for i, wi := range wave {
			if !validMask[i] {
				if results[i].RetryInspection {
					entry.inspectionFailed = true
				} else {
					entry.RejectedCandidates[wi.name] = wi.stamp
				}
				continue
			}
			if *totalFiles >= opts.MaxFiles {
				dirTruncated = true
				entry.HitEntryLimit = true
				break
			}
			*totalFiles++
			info := results[i]
			entry.Files = append(entry.Files, cachedFileEntry{
				Name:       wi.name,
				Path:       wi.path,
				Stamp:      wi.stamp,
				OnlineOnly: wi.onlineOnly || info.OnlineOnly,
				Inspected:  info,
			})
		}
	}

	if err := ctx.Err(); err != nil {
		return nil, false, false, err
	}
	entry.RacilyClean = entry.hasRacilyCleanStamp(observedAtNs)
	return entry, dirTruncated, dirProvIncomplete, nil
}

type resolvedAssignment struct {
	personID string
	name     string
	extra    *cachedFileEntry // non-nil only when the assigned file was not discovered by the directory walk
}

func (s *Service) resolveRegistryExtras(
	ctx context.Context,
	normRoots []string,
	normBrowseRoots []string,
	opts Options,
	totalEntries *int,
	totalFiles *int,
	truncated *bool,
	reg *RegistryFile,
	scannedByID map[string]cachedFileEntry,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (map[string]resolvedAssignment, map[string]cachedFileEntry, []externalDepCheck, error) {
	if reg == nil || (len(reg.Assignments) == 0 && len(reg.Visibility) == 0) {
		return nil, nil, nil, nil
	}
	assignments := make(map[string]resolvedAssignment)
	visExtras := make(map[string]cachedFileEntry)
	assignedIDs := make(map[string]struct{})
	var extDeps []externalDepCheck

	// Charge the lookup even if verification fails. Only verified extras consume a file slot.
	reserveEntry := func(fileID string) bool {
		if _, inScan := scannedByID[fileID]; inScan {
			return true
		}
		if *totalEntries >= opts.MaxEntries || *totalFiles >= opts.MaxFiles {
			*truncated = true
			return false
		}
		*totalEntries++
		return true
	}

	// Sort keys for deterministic resolution when legacy root/path aliases collide.
	assignKeys := make([]string, 0, len(reg.Assignments))
	for k := range reg.Assignments {
		assignKeys = append(assignKeys, k)
	}
	sort.Strings(assignKeys)

	scopeErr := dataless.WithoutMaterialization(func() error {
		for _, storedID := range assignKeys {
			if ctx.Err() != nil {
				return nil
			}
			assign := reg.Assignments[storedID]
			if assign.Person == "" || assign.Name == "" {
				continue
			}
			if assign.Root != "" && assign.Path != "" {
				if !reserveEntry(storedID) {
					continue
				}
				resolved, dep, rok := s.verifyAliasAssignment(ctx, normBrowseRoots, storedID, assign, scannedByID, customOnlineHook, isOnlineOnly)
				if dep != nil {
					extDeps = append(extDeps, *dep)
				}
				if !rok {
					continue
				}
				assignedIDs[storedID] = struct{}{}
				ra := resolvedAssignment{
					personID: assign.Person,
					name:     assign.Name,
				}
				if _, inScan := scannedByID[storedID]; !inScan {
					*totalFiles++
					cp := resolved
					ra.extra = &cp
				}
				assignments[storedID] = ra
				continue
			}
			rootPath, relSlash, fullPath, ok := matchAssignmentTarget(normRoots, assign)
			if !ok {
				continue
			}
			fileID := PathID(fullPath)
			if fileID != storedID {
				if assign.Location != "" {
					continue
				}
				legacyID := PathID(filepath.Join(rootPath, filepath.FromSlash(relSlash)))
				if legacyID != storedID {
					continue
				}
			}
			if fileID != storedID {
				if _, already := assignedIDs[fileID]; already {
					continue
				}
			}

			if !reserveEntry(fileID) {
				continue
			}
			if _, inScan := scannedByID[fileID]; !inScan {
				extDeps = append(extDeps, registryLocationDependency(ctx, fullPath, customOnlineHook, isOnlineOnly))
			}
			resolved, rok := s.verifyRegistryFile(ctx, rootPath, relSlash, fullPath, assign.Fingerprint, true, scannedByID, customOnlineHook, isOnlineOnly)
			if resolved.Inspected.RetryInspection {
				extDeps = append(extDeps, externalDepCheck{Path: fullPath, RetryInspection: true})
			}
			if !rok {
				continue
			}
			assignedIDs[fileID] = struct{}{}
			ra := resolvedAssignment{
				personID: assign.Person,
				name:     assign.Name,
			}
			if _, inScan := scannedByID[fileID]; !inScan {
				*totalFiles++
				cp := resolved
				ra.extra = &cp
			}
			assignments[fileID] = ra
		}

		// Also resolve visibility-only files not already in scan/assignments.
		visKeys := make([]string, 0, len(reg.Visibility))
		for k := range reg.Visibility {
			visKeys = append(visKeys, k)
		}
		sort.Strings(visKeys)

		for _, fileID := range visKeys {
			if ctx.Err() != nil {
				return nil
			}
			if _, ok := scannedByID[fileID]; ok {
				continue
			}
			if _, ok := assignments[fileID]; ok {
				continue
			}
			vis := reg.Visibility[fileID]
			if vis.Location == "" {
				continue
			}
			rootPath, relSlash, fullPath, ok := matchPathInRoots(normRoots, vis.Location)
			if !ok || PathID(fullPath) != fileID {
				continue
			}
			if !reserveEntry(fileID) {
				continue
			}
			if _, inScan := scannedByID[fileID]; !inScan {
				extDeps = append(extDeps, registryLocationDependency(ctx, fullPath, customOnlineHook, isOnlineOnly))
			}
			resolved, rok := s.verifyRegistryFile(ctx, rootPath, relSlash, fullPath, "", false, scannedByID, customOnlineHook, isOnlineOnly)
			if resolved.Inspected.RetryInspection {
				extDeps = append(extDeps, externalDepCheck{Path: fullPath, RetryInspection: true})
			}
			if !rok {
				continue
			}
			*totalFiles++
			visExtras[fileID] = resolved
		}
		return nil
	})

	return assignments, visExtras, extDeps, scopeErr
}

func registryLocationDependency(ctx context.Context, path string, customOnlineHook bool, isOnlineOnly func(context.Context, string) (bool, error)) externalDepCheck {
	dep := externalDepCheck{Path: path}
	dir, err := confined.OpenDirNoFollow(filepath.Dir(path))
	if err != nil {
		dep.ProbeErr = savedProbeError(err)
		return dep
	}
	defer dir.Close()
	meta, err := confined.StatChildNoFollow(dir, filepath.Base(path))
	if err != nil || meta.IsSymlink || !meta.IsRegular {
		dep.ProbeErr = savedProbeError(err)
		return dep
	}
	dep.Exists, dep.Stamp, dep.OnlineOnly = true, stampFromMeta(meta), meta.IsOnlineOnly
	if !dep.OnlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
		online, err := isOnlineOnly(ctx, path)
		dep.OnlineOnly = online || err != nil
	}
	return dep
}

func matchAssignmentTarget(normRoots []string, assign RegistryAssignment) (rootPath, relSlash, fullPath string, ok bool) {
	if assign.Location != "" {
		return matchPathInRoots(normRoots, assign.Location)
	}
	if assign.Root == "" || assign.Path == "" {
		return "", "", "", false
	}
	cleanedRel, ok := cleanBrowseRelPath(assign.Path, true)
	if !ok {
		return "", "", "", false
	}
	for _, r := range normRoots {
		if PathID(r) == assign.Root {
			return r, cleanedRel, filepath.Join(r, filepath.FromSlash(cleanedRel)), true
		}
	}
	return "", "", "", false
}

func matchPathInRoots(normRoots []string, rawPath string) (rootPath, relSlash, fullPath string, ok bool) {
	norm := normalizeConfiguredPath(rawPath)
	if norm == "" {
		return "", "", "", false
	}
	// normRoots is sorted longest-first.
	for _, r := range normRoots {
		if norm == r || !isPathWithinRoot(norm, r) {
			continue
		}
		rel, err := filepath.Rel(r, norm)
		if err != nil || rel == "" || rel == "." {
			continue
		}
		cleanedRel, valid := cleanBrowseRelPath(filepath.ToSlash(rel), true)
		if !valid {
			continue
		}
		return r, cleanedRel, norm, true
	}
	return "", "", "", false
}

func cleanBrowseRelPath(relSlash string, durable bool) (string, bool) {
	if relSlash == "" || strings.ContainsRune(relSlash, 0) || strings.ContainsRune(relSlash, '\\') {
		return "", false
	}
	if strings.HasPrefix(relSlash, "/") || strings.HasSuffix(relSlash, "/") {
		return "", false
	}
	if !durable && len(relSlash) > maxBrowsePathLength {
		return "", false
	}
	parts := strings.Split(relSlash, "/")
	if !durable && len(parts) > maxBrowsePathDepth {
		return "", false
	}
	for _, seg := range parts {
		if seg == "" || seg == "." || seg == ".." || strings.ContainsAny(seg, ":\x00") {
			return "", false
		}
	}
	return relSlash, true
}

func (s *Service) verifyAliasAssignment(
	ctx context.Context,
	normBrowseRoots []string,
	storedID string,
	assign RegistryAssignment,
	scannedByID map[string]cachedFileEntry,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (cachedFileEntry, *externalDepCheck, bool) {
	root, parts, err := selectBrowseRootAndParts(normBrowseRoots, assign.Root, assign.Path, true)
	if err != nil || len(parts) == 0 {
		return cachedFileEntry{}, nil, false
	}
	relClean := strings.Join(parts, "/")
	rootFD, parentFD, resolvedParentParts, visited, err := openBrowseDirResolved(root, parts[:len(parts)-1])
	if err != nil {
		return cachedFileEntry{}, &externalDepCheck{
			IsAlias:   true,
			AliasRoot: root,
			AliasRel:  relClean,
			Exists:    false,
			ProbeErr:  savedProbeError(err),
		}, false
	}
	defer func() {
		if parentFD != rootFD {
			_ = parentFD.Close()
		}
		_ = rootFD.Close()
	}()

	aliasBase := parts[len(parts)-1]
	targetParentFD, closeFDs, targetBase, targetFullPath, meta, serr := resolveBrowseChild(
		root, rootFD, parentFD, resolvedParentParts, aliasBase, visited,
	)
	defer func() {
		for i := len(closeFDs) - 1; i >= 0; i-- {
			_ = closeFDs[i].Close()
		}
	}()
	if serr != nil || meta.IsSymlink || !meta.IsRegular {
		return cachedFileEntry{}, &externalDepCheck{
			IsAlias:   true,
			AliasRoot: root,
			AliasRel:  relClean,
			Exists:    false,
			ProbeErr:  savedProbeError(serr),
		}, false
	}
	// If the symlink was retargeted to a different target path, invalidate the durable assignment.
	if PathID(targetFullPath) != storedID {
		return cachedFileEntry{}, &externalDepCheck{
			IsAlias:     true,
			AliasRoot:   root,
			AliasRel:    relClean,
			AliasTarget: targetFullPath,
			Exists:      true,
			Stamp:       stampFromMeta(meta),
		}, false
	}
	if assign.Location != "" && PathKey(targetFullPath) != PathKey(assign.Location) {
		return cachedFileEntry{}, &externalDepCheck{
			IsAlias:     true,
			AliasRoot:   root,
			AliasRel:    relClean,
			AliasTarget: targetFullPath,
			Exists:      true,
			Stamp:       stampFromMeta(meta),
		}, false
	}
	onlineOnly := meta.IsOnlineOnly
	if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
		if o, oerr := isOnlineOnly(ctx, targetFullPath); oerr != nil || o {
			onlineOnly = true
		}
	}
	stamp := stampFromMeta(meta)
	dep := &externalDepCheck{
		IsAlias:     true,
		AliasRoot:   root,
		AliasRel:    relClean,
		AliasTarget: targetFullPath,
		Exists:      true,
		OnlineOnly:  onlineOnly,
		Stamp:       stamp,
	}
	if !onlineOnly && assign.Fingerprint != "" {
		fp, ferr := s.getOrComputeBrowseFP(targetParentFD, targetBase, targetFullPath, stamp, nil)
		if ferr != nil {
			if errors.Is(ferr, confined.ErrOnlineOnly) {
				onlineOnly = true
				dep.OnlineOnly = true
			} else {
				dep.RetryInspection = true
				return cachedFileEntry{}, dep, false
			}
		} else if fp != assign.Fingerprint {
			return cachedFileEntry{}, dep, false
		}
	}
	if prev, exists := scannedByID[storedID]; exists && prev.Stamp == stamp && (!onlineOnly || prev.OnlineOnly) {
		return prev, dep, true
	}
	suffixKind, needsContent := ClassifyBySuffix(aliasBase)
	if suffixKind == "" && !needsContent {
		return cachedFileEntry{}, dep, false
	}
	useHeaderCache := aliasBase == targetBase
	var info inspectedFile
	if onlineOnly {
		info = inspectedFile{Kind: onlineOnlyKind(suffixKind, needsContent), OnlineOnly: true}
	} else if cached, ok := s.cache.getHeader(targetFullPath, stamp); useHeaderCache && ok {
		info = cached
	} else {
		observedAtNs := s.observationNs()
		insp, ierr := s.inspectFile(targetParentFD, filepath.Base(filepath.Dir(targetFullPath)), targetBase, meta, suffixKind, needsContent)
		if ierr != nil {
			if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
				onlineOnly = true
				dep.OnlineOnly = true
				info = inspectedFile{Kind: onlineOnlyKind(suffixKind, needsContent), OnlineOnly: true}
			} else {
				dep.RetryInspection = true
				return cachedFileEntry{}, dep, false
			}
		} else if insp.OnlineOnly {
			onlineOnly = true
			dep.OnlineOnly = true
			info = insp
		} else {
			if useHeaderCache {
				s.cache.putHeader(targetFullPath, stamp, insp, observedAtNs)
			}
			info = insp
		}
	}
	if info.Kind == "" || info.HeaderOnlySkipped {
		return cachedFileEntry{}, dep, false
	}
	return cachedFileEntry{
		Name:       aliasBase,
		Path:       targetFullPath,
		Stamp:      stamp,
		OnlineOnly: onlineOnly || info.OnlineOnly,
		Inspected:  info,
	}, dep, true
}

func (s *Service) verifyRegistryFile(
	ctx context.Context,
	rootPath, relSlash, fullPath, expectedFP string,
	checkFP bool,
	scannedByID map[string]cachedFileEntry,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (cachedFileEntry, bool) {
	parentFD, ownsParent, base, err := openRelParentNoFollow(rootPath, relSlash)
	if err != nil {
		return cachedFileEntry{Inspected: inspectedFile{RetryInspection: retrySavedProbe(err)}}, false
	}
	defer func() {
		if ownsParent && parentFD != nil {
			_ = parentFD.Close()
		}
	}()

	meta, err := confined.StatChildNoFollow(parentFD, base)
	if err != nil || meta.IsSymlink || !meta.IsRegular {
		return cachedFileEntry{Inspected: inspectedFile{RetryInspection: retrySavedProbe(err)}}, false
	}
	onlineOnly := meta.IsOnlineOnly
	if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
		if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
			onlineOnly = true
		}
	}
	stamp := stampFromMeta(meta)

	if checkFP && !onlineOnly {
		fp, ferr := s.getOrComputeBrowseFP(parentFD, base, fullPath, stamp, nil)
		if ferr != nil {
			if errors.Is(ferr, confined.ErrOnlineOnly) {
				onlineOnly = true
			} else {
				return cachedFileEntry{Inspected: inspectedFile{RetryInspection: true}}, false
			}
		} else if fp != expectedFP {
			return cachedFileEntry{}, false
		}
	}

	fileID := PathID(fullPath)
	if prev, exists := scannedByID[fileID]; exists && prev.Stamp == stamp && (!onlineOnly || prev.OnlineOnly) {
		return prev, true
	}

	suffixKind, needsContent := ClassifyBySuffix(base)
	if suffixKind == "" && !needsContent {
		return cachedFileEntry{}, false
	}
	var info inspectedFile
	if onlineOnly {
		info = inspectedFile{
			Kind:       onlineOnlyKind(suffixKind, needsContent),
			OnlineOnly: true,
		}
	} else if cached, ok := s.cache.getHeader(fullPath, stamp); ok {
		info = cached
	} else {
		parentName := filepath.Base(filepath.Dir(fullPath))
		observedAtNs := s.observationNs()
		insp, ierr := s.inspectFile(parentFD, parentName, base, meta, suffixKind, needsContent)
		if ierr != nil {
			return cachedFileEntry{Inspected: inspectedFile{RetryInspection: true}}, false
		}
		s.cache.putHeader(fullPath, stamp, insp, observedAtNs)
		info = insp
	}
	if info.Kind == "" || info.HeaderOnlySkipped {
		return cachedFileEntry{}, false
	}
	return cachedFileEntry{
		Name:       base,
		Path:       fullPath,
		Stamp:      stamp,
		OnlineOnly: onlineOnly || info.OnlineOnly,
		Inspected:  info,
	}, true
}

func openRelParentNoFollow(absRoot, relSlash string) (*os.File, bool, string, error) {
	rootFD, err := confined.OpenDirNoFollow(absRoot)
	if err != nil {
		return nil, false, "", err
	}
	parts := strings.Split(relSlash, "/")
	cur := rootFD
	for _, seg := range parts[:len(parts)-1] {
		next, oerr := confined.OpenChildDirNoFollow(cur, seg)
		_ = cur.Close()
		if oerr != nil {
			return nil, false, "", oerr
		}
		cur = next
	}
	return cur, true, parts[len(parts)-1], nil
}

func (s *Service) getOrComputeBrowseFP(parentFD *os.File, name, fullPath string, expectedStamp FileStamp, buffer []byte) (string, error) {
	if fp, ok := s.cache.getBrowseFP(fullPath, expectedStamp); ok {
		return fp, nil
	}
	observedAtNs := s.observationNs()
	fp, actualStamp, err := s.browseFingerprint(parentFD, name, buffer)
	if err != nil {
		return "", err
	}
	if actualStamp != expectedStamp {
		return "", os.ErrInvalid
	}
	s.cache.putBrowseFP(fullPath, expectedStamp, fp, observedAtNs)
	return fp, nil
}

func (s *Service) attachDesktopSelections(
	ctx context.Context,
	lib *Library,
	normRoots []string,
	locations map[string]string,
	stamps map[string]FileStamp,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) error {
	if lib == nil || len(normRoots) == 0 {
		return nil
	}
	fingerprintBuffer := make([]byte, browseSampleBytes)
	attachOne := func(f *LibraryFile) {
		if f.Status == StatusOnlineOnly || f.OnlineOnly {
			return
		}
		fullPath, ok := locations[f.ID]
		if !ok || fullPath == "" {
			return
		}
		expectedStamp, ok := stamps[f.ID]
		if !ok {
			return
		}
		rootPath, relSlash, _, matched := matchPathInRoots(normRoots, fullPath)
		if !matched {
			return
		}
		if _, ok := cleanBrowseRelPath(relSlash, false); !ok {
			return
		}
		parentFD, ownsParent, base, err := openRelParentNoFollow(rootPath, relSlash)
		if err != nil {
			return
		}
		defer func() {
			if ownsParent && parentFD != nil {
				_ = parentFD.Close()
			}
		}()
		meta, serr := confined.StatChildNoFollow(parentFD, base)
		if serr != nil || meta.IsSymlink || !meta.IsRegular {
			return
		}
		online := meta.IsOnlineOnly
		if !online && (customOnlineHook || runtime.GOOS == "windows") {
			if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
				online = true
			}
		}
		if online {
			f.Status = StatusOnlineOnly
			f.OnlineOnly = true
			return
		}
		if stampFromMeta(meta) != expectedStamp {
			return
		}
		fp, ferr := s.getOrComputeBrowseFP(parentFD, base, fullPath, expectedStamp, fingerprintBuffer)
		if ferr != nil {
			if errors.Is(ferr, confined.ErrOnlineOnly) {
				f.Status = StatusOnlineOnly
				f.OnlineOnly = true
			}
			return
		}
		if version := ComputeFileVersion(fullPath, expectedStamp, fp); version != "" {
			f.Selection = &LibrarySelection{
				Root:        PathID(rootPath),
				Path:        relSlash,
				FileVersion: version,
			}
		}
	}

	return dataless.WithoutMaterialization(func() error {
		for i := range lib.Unassigned {
			if ctx.Err() != nil {
				return nil
			}
			attachOne(&lib.Unassigned[i])
		}
		for i := range lib.People {
			for j := range lib.People[i].Files {
				if ctx.Err() != nil {
					return nil
				}
				attachOne(&lib.People[i].Files[j])
			}
		}
		return nil
	})
}

type enrichFileMeta struct {
	entry            cachedFileEntry
	siblingIndexes   map[string]FileStamp
	hidden           bool
	catalogIndexable bool
}

func (s *Service) assembleLibrary(
	ctx context.Context,
	scannedDirs []scannedDirResult,
	normRoots []string,
	normBrowseRoots []string,
	scanRoots []string,
	normMG string,
	opts Options,
	totalEntries int,
	totalFiles int,
	registryPath string,
	reg *RegistryFile,
	truncated bool,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*Library, map[string]string, map[string]FileStamp, assembledMeta, error) {
	// Collect all MyGenomesEntry overlays from scanned directories.
	var allOverlays []*MyGenomesEntry
	catalogByFolder := make(map[string]*MyGenomesEntry) // PathKey(folder) -> catalog
	unreadableByFolder := make(map[string]bool)
	unreadableCatalogs := make(map[string]bool) // folder -> onlineOnly
	workspaceStamps := make(map[string]*FileStamp)
	provenanceIncomplete := false
	provenanceOnlineOnly := false
	catalogFileOwner := make(map[string]string) // pathKey(filePath) -> personID
	catalogFileHidden := make(map[string]bool)  // pathKey(filePath) -> hidden
	scannedByID := make(map[string]cachedFileEntry)
	dirsByPath := make(map[string]*cachedDirEntry, len(scannedDirs))
	wsByFolder := make(map[string]*SampleWorkspace, len(scannedDirs))

	for _, sd := range scannedDirs {
		if sd.entry != nil {
			dirsByPath[PathKey(sd.entry.Path)] = sd.entry
			if sd.workspace != nil {
				wsByFolder[sd.entry.Path] = sd.workspace
			}
		}
		if sd.entry.HasWorkspace {
			st := sd.entry.WorkspaceStamp
			workspaceStamps[sd.entry.Path] = &st
		}
		if sd.entry.HasCatalog {
			if sd.entry.Catalog.Unreadable {
				unreadableByFolder[sd.entry.Path] = true
				unreadableCatalogs[sd.entry.Path] = sd.entry.Catalog.OnlineOnly
				provenanceIncomplete = true
				if sd.entry.Catalog.OnlineOnly {
					provenanceOnlineOnly = true
				}
			}
			if sd.entry.Catalog.Entry != nil {
				ov := sd.entry.Catalog.Entry
				allOverlays = append(allOverlays, ov)
				catalogByFolder[PathKey(sd.entry.Path)] = ov
				pid := PathID(ov.Folder)
				if !ov.Removed {
					for _, cf := range ov.Files {
						if _, ok := genomeRoles[cf.Role]; !ok {
							continue
						}
						pk := PathKey(cf.Path)
						catalogFileOwner[pk] = pid
						if cf.Hidden {
							catalogFileHidden[pk] = true
						}
					}
				}
			}
		}
		for _, f := range sd.entry.Files {
			scannedByID[PathID(f.Path)] = f
		}
	}

	prot := buildCatalogProtectionIndex(allOverlays, scanRoots)

	// Resolve persisted library.json assignments and visibility-only entries.
	regAssignments, visExtras, extDeps, err := s.resolveRegistryExtras(ctx, scanRoots, normBrowseRoots, opts, &totalEntries, &totalFiles, &truncated, reg, scannedByID, customOnlineHook, isOnlineOnly)
	if err != nil {
		return nil, nil, nil, assembledMeta{}, err
	}

	peopleMap := make(map[string]*LibraryPerson)
	personOverlay := make(map[string]*MyGenomesEntry)
	personFolders := make(map[string][2]string) // personID -> [ownerPath, rootPath]
	var unassigned []LibraryFile
	var unlisted []LibraryFile
	unlistedOwners := make(map[string]string)
	fullStampsByID := make(map[string]FileStamp)
	locationsByID := make(map[string]string)
	enrichMetaByID := make(map[string]enrichFileMeta)

	var regOrigins map[string]Origin
	if reg != nil {
		regOrigins = reg.Origins
	}

	ensurePerson := func(personID, defaultName, ownerPath, rootPath string) *LibraryPerson {
		if p, exists := peopleMap[personID]; exists {
			if ownerPath != "" && rootPath != "" {
				if _, hasFolder := personFolders[personID]; !hasFolder {
					personFolders[personID] = [2]string{ownerPath, rootPath}
				}
			}
			if ownerPath != "" && unreadableByFolder[ownerPath] {
				p.CatalogUnreadable = true
			}
			return p
		}
		ov := catalogByFolder[PathKey(ownerPath)]
		name := defaultName
		var note, relationship, firstTested string
		if ov != nil {
			if ov.Name != "" {
				name = ov.Name
			}
			note = ov.Note
			relationship = ov.Relationship
			firstTested = ov.FirstTested
			personOverlay[personID] = ov
		}
		if reg != nil {
			if edit, ok := reg.People[personID]; ok {
				if edit.Name != "" {
					name = edit.Name
				}
				if edit.Note != "" {
					note = edit.Note
				}
				if edit.Relationship != "" {
					relationship = edit.Relationship
				}
				if edit.FirstTested != "" {
					firstTested = edit.FirstTested
				}
			}
		}

		p := &LibraryPerson{
			ID:           personID,
			Name:         name,
			Files:        []LibraryFile{},
			Note:         note,
			Relationship: relationship,
			FirstTested:  firstTested,
		}
		if ownerPath != "" && rootPath != "" {
			personFolders[personID] = [2]string{ownerPath, rootPath}
		}
		if ownerPath != "" && unreadableByFolder[ownerPath] {
			p.CatalogUnreadable = true
		}
		peopleMap[personID] = p
		return p
	}

	// Ensure active My Genomes catalog entries appear even if their folder currently has 0 files.
	for _, sd := range scannedDirs {
		if !sd.entry.HasCatalog || sd.entry.listingErr != nil {
			continue
		}
		ov := sd.entry.Catalog.Entry
		if ov != nil && ov.Removed {
			continue
		}
		pid := PathID(sd.entry.Path)
		if reg != nil && reg.People[pid].Removed {
			continue
		}
		defaultName := filepath.Base(sd.entry.Path)
		if ov != nil && ov.Name != "" {
			defaultName = ov.Name
		}
		ensurePerson(pid, defaultName, sd.entry.Path, sd.root)
	}

	// Find nearest enclosing catalog folder (and whether any enclosing catalog is unreadable).
	findEnclosingCatalog := func(dirPath, rootPath string) (*MyGenomesEntry, string, bool) {
		var nearest *MyGenomesEntry
		nearestFolder := ""
		anyUnreadable := false
		cur := dirPath
		for {
			if unreadableByFolder[cur] {
				anyUnreadable = true
			}
			if nearest == nil {
				if ov, ok := catalogByFolder[PathKey(cur)]; ok {
					nearest = ov
					nearestFolder = cur
				}
			}
			if cur == rootPath {
				break
			}
			parent := filepath.Dir(cur)
			if parent == cur || !isPathWithinRoot(parent, rootPath) {
				break
			}
			cur = parent
		}
		return nearest, nearestFolder, anyUnreadable
	}

	for _, sd := range scannedDirs {
		folder := sd.entry.Path
		root := sd.root
		ws := sd.workspace

		enclosingCat, catFolder, enclosingUnreadable := findEnclosingCatalog(folder, root)
		var owner string
		var ownerName string
		assignOwner := false

		if enclosingCat != nil {
			owner = catFolder
			ownerName = enclosingCat.Name
			if ownerName == "" {
				ownerName = filepath.Base(catFolder)
			}
			assignOwner = !enclosingCat.Removed
		} else {
			start := folder
			if ws != nil && ws.Folder != "" {
				start = ws.Folder
			}
			detectedOwner, detected := PersonFolder(start, root)
			if detected {
				owner = detectedOwner
				ownerName = DisplayName(filepath.Base(owner))
				assignOwner = true
			} else {
				owner = start
				ownerName = filepath.Base(owner)
				assignOwner = !IsPeopleContainer(start) && !hasUnownedProcessingSegment(folder, root)
			}
		}

		for _, f := range sd.entry.Files {
			fileID := PathID(f.Path)
			pk := PathKey(f.Path)
			fullStampsByID[fileID] = f.Stamp
			locationsByID[fileID] = f.Path

			targetPersonID := ""
			targetOwner := owner
			targetOwnerName := ownerName
			isAssigned := assignOwner
			excludedHidden := false

			if ra, ok := regAssignments[fileID]; ok {
				// Persisted registry assignment overrides folder-detected owner.
				targetPersonID = ra.personID
				targetOwnerName = ra.name
				targetOwner = ""
				if pair, exists := personFolders[ra.personID]; exists {
					targetOwner = pair[0]
				}
				isAssigned = true
			} else if claimedPID, ok := catalogFileOwner[pk]; ok {
				targetPersonID = claimedPID
				isAssigned = true
				if pair, exists := personFolders[claimedPID]; exists {
					targetOwner = pair[0]
				}
			} else if isAssigned {
				targetPersonID = PathID(targetOwner)
				// Check catalog exclusion for files inside an active catalog folder.
				// Matching library_mygenomes.py:404-412: excluded files not claimed by another
				// catalog are hidden (unlisted), NOT remotely visible unassigned files!
				if enclosingCat != nil && !enclosingCat.Removed {
					if _, excl := enclosingCat.ExcludedPathKeys[pk]; excl {
						excludedHidden = true
						isAssigned = false
						targetPersonID = ""
					}
				}
			}

			// Check if person was removed via registry or catalog.
			if isAssigned && targetPersonID != "" {
				if reg != nil && reg.People[targetPersonID].Removed {
					isAssigned = false
					targetPersonID = ""
				} else if targetOwner != "" {
					if ov := catalogByFolder[PathKey(targetOwner)]; ov != nil && ov.Removed {
						isAssigned = false
						targetPersonID = ""
					}
				}
			}

			origin := EffectiveOriginWithIdentity(fileID, f.Path, fileIdentityFromStamp(f.Stamp), regOrigins, allOverlays, prot)

			status := StatusReady
			if f.OnlineOnly {
				status = StatusOnlineOnly
			}

			// Build pre-enrichment LibraryFile before version hashing.
			lf := LibraryFile{
				ID:             fileID,
				Name:           f.Name,
				Kind:           f.Inspected.Kind,
				SizeBytes:      f.Stamp.Size,
				Status:         status,
				OnlineOnly:     f.OnlineOnly,
				Origin:         origin,
				withholdRemote: enclosingUnreadable,
			}

			if isAssigned && targetOwner != "" && folder != targetOwner && isPathWithinRoot(folder, targetOwner) {
				if rel, err := filepath.Rel(targetOwner, folder); err == nil && rel != "." && rel != "" {
					lf.Folder = filepath.ToSlash(rel)
				}
			}

			// Apply SampleWorkspace facts (overrides + detected) BEFORE version hash.
			if !f.OnlineOnly && ws != nil {
				fpVal := f.Fingerprint
				ws.ApplyFacts(&lf, f.Path, func() string { return fpVal })
			}

			hidden := catalogFileHidden[pk] || excludedHidden
			if reg != nil {
				if vis, ok := reg.Visibility[fileID]; ok && vis.Hidden {
					hidden = true
				}
			}

			enrichMetaByID[fileID] = enrichFileMeta{
				entry:          f,
				siblingIndexes: sd.entry.IndexFiles,
				hidden:         hidden,
			}

			if hidden {
				unlistedOwners[fileID] = targetPersonID
				if isAssigned && targetPersonID != "" && targetOwner != "" {
					if normMG := normalizeConfiguredPath(s.opts.MyGenomesRoot); normMG != "" && isGenomeWorkspaceFolder(targetOwner, enclosingCat != nil, normMG) {
						ensurePerson(targetPersonID, targetOwnerName, targetOwner, root)
					}
				}
				unlisted = append(unlisted, lf)
				continue
			}

			if !isAssigned || targetPersonID == "" {
				unassigned = append(unassigned, lf)
				continue
			}

			p := ensurePerson(targetPersonID, targetOwnerName, targetOwner, root)
			if enclosingUnreadable {
				p.CatalogUnreadable = true
			}
			p.Files = append(p.Files, lf)
		}
	}

	// Include external catalogued [[files]] ONLY from readable, active My Genomes entries
	// discovered under the explicitly configured MyGenomesRoot (never arbitrary scan roots).
	for _, ov := range allOverlays {
		if ctx.Err() != nil {
			break
		}
		if ov == nil || ov.Removed || len(ov.Files) == 0 {
			continue
		}
		if dir := dirsByPath[PathKey(ov.Folder)]; dir != nil && dir.listingErr != nil {
			continue
		}
		if normMG == "" || !isPathWithinRoot(ov.Folder, normMG) || ov.Folder == normMG || unreadableByFolder[ov.Folder] {
			continue
		}
		pid := PathID(ov.Folder)
		if reg != nil && reg.People[pid].Removed {
			continue
		}
		// Determine external source root (shortest directory among external files in this entry)
		// so nested generated subfolders like WGSEv6/unmapped.bam record Folder="WGSEv6".
		extDirs := make([]string, 0, len(ov.Files))
		for _, cf := range ov.Files {
			if _, ok := genomeRoles[cf.Role]; !ok || cf.Path == "" || IsNetworkPath(cf.Path) {
				continue
			}
			if _, already := scannedByID[PathID(cf.Path)]; already {
				continue
			}
			extDirs = append(extDirs, filepath.Dir(cf.Path))
		}
		externalBaseDir := func(fileDir string) string {
			best := ""
			for _, cand := range extDirs {
				if cand == fileDir || isPathWithinRoot(fileDir, cand) {
					if best == "" || len(cand) < len(best) {
						best = cand
					}
				}
			}
			return best
		}

		for _, cf := range ov.Files {
			if ctx.Err() != nil {
				break
			}
			if _, ok := genomeRoles[cf.Role]; !ok || cf.Path == "" || IsNetworkPath(cf.Path) || !filepath.IsAbs(cf.Path) {
				continue
			}
			pk := PathKey(cf.Path)
			if _, excluded := ov.ExcludedPathKeys[pk]; excluded {
				continue
			}
			fileID := PathID(cf.Path)
			if _, already := scannedByID[fileID]; already {
				continue
			}
			if _, already := locationsByID[fileID]; already {
				continue
			}
			if totalEntries >= opts.MaxEntries || totalFiles >= opts.MaxFiles {
				truncated = true
				break
			}
			totalEntries++
			parentDir := filepath.Dir(cf.Path)
			base := filepath.Base(cf.Path)
			if !IsVisibleName(base) {
				continue
			}
			parentFD, oerr := confined.OpenDirNoFollow(parentDir)
			if oerr != nil {
				extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: false, ProbeErr: savedProbeError(oerr)})
				continue
			}
			meta, serr := confined.StatChildNoFollow(parentFD, base)
			if serr != nil || meta.IsSymlink || !meta.IsRegular {
				_ = parentFD.Close()
				extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: false, ProbeErr: savedProbeError(serr)})
				continue
			}
			stamp := stampFromMeta(meta)
			onlineOnly := meta.IsOnlineOnly
			if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
				if off, err := isOnlineOnly(ctx, cf.Path); err != nil || off {
					onlineOnly = true
				}
			}
			suffixKind, needsContent := ClassifyBySuffix(base)
			if suffixKind == "" && !needsContent {
				_ = parentFD.Close()
				extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: true, OnlineOnly: onlineOnly, Stamp: stamp})
				continue
			}
			var info inspectedFile
			if onlineOnly {
				k := onlineOnlyKind(suffixKind, needsContent)
				if k == "" {
					_ = parentFD.Close()
					extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: true, OnlineOnly: true, Stamp: stamp})
					continue
				}
				info = inspectedFile{Kind: k, OnlineOnly: true}
			} else {
				var ierr error
				info, ierr = s.inspectFile(parentFD, filepath.Base(parentDir), base, meta, suffixKind, needsContent)
				if ierr != nil {
					if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
						onlineOnly = true
						k := onlineOnlyKind(suffixKind, needsContent)
						if k == "" {
							_ = parentFD.Close()
							extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: true, OnlineOnly: true, Stamp: stamp})
							continue
						}
						info = inspectedFile{Kind: k, OnlineOnly: true}
					} else {
						_ = parentFD.Close()
						extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: true, OnlineOnly: onlineOnly, Stamp: stamp, RetryInspection: true})
						continue
					}
				} else if info.OnlineOnly {
					onlineOnly = true
				}
				if info.HeaderOnlySkipped || info.Kind == "" {
					_ = parentFD.Close()
					extDeps = append(extDeps, externalDepCheck{Path: cf.Path, Exists: true, OnlineOnly: onlineOnly, Stamp: stamp})
					continue
				}
			}
			siblingIndexes := make(map[string]FileStamp)
			for _, idxName := range companionIndexNamesForFile(base, info.Kind) {
				idxPath := filepath.Join(parentDir, idxName)
				if im, iserr := confined.StatChildNoFollow(parentFD, idxName); iserr == nil && !im.IsSymlink && im.IsRegular {
					istamp := stampFromMeta(im)
					siblingIndexes[idxName] = istamp
					extDeps = append(extDeps, externalDepCheck{Path: idxPath, Exists: true, OnlineOnly: im.IsOnlineOnly, Stamp: istamp})
				} else {
					extDeps = append(extDeps, externalDepCheck{Path: idxPath, Exists: false})
				}
			}
			_ = parentFD.Close()

			totalFiles++
			extDeps = append(extDeps, externalDepCheck{
				Path:       cf.Path,
				Exists:     true,
				OnlineOnly: onlineOnly,
				Stamp:      stamp,
			})
			fe := cachedFileEntry{
				Name:       base,
				Path:       cf.Path,
				Stamp:      stamp,
				OnlineOnly: onlineOnly,
				Inspected:  info,
			}
			fullStampsByID[fileID] = stamp
			locationsByID[fileID] = cf.Path

			// Apply aggregate effective origin across all catalogs & lab protection index.
			origin := EffectiveOriginWithIdentity(fileID, cf.Path, fileIdentityFromStamp(stamp), regOrigins, allOverlays, prot)
			status := StatusReady
			if onlineOnly {
				status = StatusOnlineOnly
			}
			lf := LibraryFile{
				ID:         fileID,
				Name:       base,
				Kind:       info.Kind,
				SizeBytes:  stamp.Size,
				Status:     status,
				OnlineOnly: onlineOnly,
				Origin:     origin,
			}
			if extRoot := externalBaseDir(parentDir); extRoot != "" && parentDir != extRoot {
				if rel, err := filepath.Rel(extRoot, parentDir); err == nil && rel != "." && rel != "" {
					lf.Folder = filepath.ToSlash(rel)
				}
			}
			if !onlineOnly {
				if ws := wsByFolder[ov.Folder]; ws != nil {
					ws.ApplyFacts(&lf, cf.Path, func() string { return "" })
				}
			}
			hidden := cf.Hidden || catalogFileHidden[pk]
			if reg != nil {
				if vis, ok := reg.Visibility[fileID]; ok && vis.Hidden {
					hidden = true
				}
			}
			enrichMetaByID[fileID] = enrichFileMeta{
				entry:            fe,
				siblingIndexes:   siblingIndexes,
				hidden:           hidden,
				catalogIndexable: true,
			}
			if hidden {
				unlistedOwners[fileID] = pid
				unlisted = append(unlisted, lf)
				continue
			}
			pName := ov.Name
			if pName == "" {
				pName = filepath.Base(ov.Folder)
			}
			p := ensurePerson(pid, pName, ov.Folder, ov.Folder)
			p.Files = append(p.Files, lf)
		}
	}

	// Include extra files from registry.assignments not discovered during the directory walk.
	for fileID, ra := range regAssignments {
		if ra.extra == nil {
			continue
		}
		f := *ra.extra
		pk := PathKey(f.Path)
		fullStampsByID[fileID] = f.Stamp
		locationsByID[fileID] = f.Path

		origin := EffectiveOriginWithIdentity(fileID, f.Path, fileIdentityFromStamp(f.Stamp), regOrigins, allOverlays, prot)
		status := StatusReady
		if f.OnlineOnly {
			status = StatusOnlineOnly
		}
		lf := LibraryFile{
			ID:         fileID,
			Name:       f.Name,
			Kind:       f.Inspected.Kind,
			SizeBytes:  f.Stamp.Size,
			Status:     status,
			OnlineOnly: f.OnlineOnly,
			Origin:     origin,
		}
		hidden := catalogFileHidden[pk]
		if reg != nil {
			if vis, ok := reg.Visibility[fileID]; ok && vis.Hidden {
				hidden = true
			}
		}
		enrichMetaByID[fileID] = enrichFileMeta{entry: f, hidden: hidden}
		if hidden {
			unlistedOwners[fileID] = ra.personID
			unlisted = append(unlisted, lf)
			continue
		}
		if reg != nil && reg.People[ra.personID].Removed {
			unassigned = append(unassigned, lf)
			continue
		}
		p := ensurePerson(ra.personID, ra.name, "", "")
		p.Files = append(p.Files, lf)
	}

	// Include visibility-only files not discovered during the directory walk.
	for fileID, f := range visExtras {
		pk := PathKey(f.Path)
		fullStampsByID[fileID] = f.Stamp
		locationsByID[fileID] = f.Path

		origin := EffectiveOriginWithIdentity(fileID, f.Path, fileIdentityFromStamp(f.Stamp), regOrigins, allOverlays, prot)
		status := StatusReady
		if f.OnlineOnly {
			status = StatusOnlineOnly
		}
		lf := LibraryFile{
			ID:         fileID,
			Name:       f.Name,
			Kind:       f.Inspected.Kind,
			SizeBytes:  f.Stamp.Size,
			Status:     status,
			OnlineOnly: f.OnlineOnly,
			Origin:     origin,
		}
		hidden := catalogFileHidden[pk]
		if reg != nil {
			if vis, ok := reg.Visibility[fileID]; ok && vis.Hidden {
				hidden = true
			}
		}
		enrichMetaByID[fileID] = enrichFileMeta{entry: f, hidden: hidden}
		if hidden {
			unlisted = append(unlisted, lf)
		} else {
			unassigned = append(unassigned, lf)
		}
	}

	// Include manually created people from library.json if present.
	if reg != nil {
		for pid, edit := range reg.People {
			if _, exists := peopleMap[pid]; exists || !edit.Created || edit.Removed || strings.TrimSpace(edit.Name) == "" {
				continue
			}
			peopleMap[pid] = &LibraryPerson{
				ID:           pid,
				Name:         strings.TrimSpace(edit.Name),
				Files:        []LibraryFile{},
				Note:         edit.Note,
				Relationship: edit.Relationship,
				FirstTested:  edit.FirstTested,
			}
		}
	}

	people := make([]LibraryPerson, 0, len(peopleMap))
	for pid, p := range peopleMap {
		SortFiles(p.Files)
		applyPrimaryMarks(p, personOverlay[pid], reg, locationsByID)
		applyReadDiagnostics(p, personOverlay[pid], reg, locationsByID, fullStampsByID)
		people = append(people, *p)
	}
	SortPeople(people)
	if normMG != "" && len(allOverlays) > 1 {
		markOwnershipConflicts(people, locationsByID, personOverlay, catalogByFolder)
	}

	if unassigned == nil {
		unassigned = []LibraryFile{}
	}
	SortFiles(unassigned)

	if unlisted == nil {
		unlisted = []LibraryFile{}
	}
	SortFiles(unlisted)

	lib := &Library{
		People:     people,
		Unassigned: unassigned,
		Unlisted:   unlisted,
		Truncated:  truncated,
	}

	// Compute authoritative mutation version BEFORE enrichment so mutations see a stable hash.
	regRev := ""
	if reg != nil {
		regRev = reg.Revision
	}
	lib.Version = computePythonLibraryVersion(registryPath, regRev, lib, fullStampsByID)

	// Enrich snapshot AFTER computing lib.Version.
	verdicts := readVariantVerdictsFile(ctx, variantVerdictsPathForRegistry(registryPath), isOnlineOnly)
	checksIncomplete := false
	for _, sd := range scannedDirs {
		checksIncomplete = checksIncomplete || sd.entry.retryInspection()
	}
	for _, dep := range extDeps {
		checksIncomplete = checksIncomplete || dep.RetryInspection
	}
	variantHeaders := make(map[string]*VariantHeader)
	enrichFile := func(lf *LibraryFile, listed bool) {
		em, ok := enrichMetaByID[lf.ID]
		if !ok {
			return
		}
		checksIncomplete = checksIncomplete || em.entry.Inspected.RetryInspection
		lf.Location = em.entry.Path
		if !em.hidden {
			lf.Generation = FileGeneration(lf.ID, em.entry.Stamp)
		}
		if em.entry.OnlineOnly || lf.Status == StatusOnlineOnly {
			return
		}
		if !listed && (lf.Kind == KindVCF || lf.Kind == KindGVCF) {
			return
		}
		if s.applyHeaderFactsAndReadiness(lf, em.entry, em.siblingIndexes, normRoots, em.catalogIndexable, verdicts) {
			checksIncomplete = true
		}
		if listed && em.entry.Inspected.VariantHeader != nil {
			variantHeaders[lf.ID] = em.entry.Inspected.VariantHeader
		}
	}

	for i := range lib.People {
		p := &lib.People[i]
		if pair, ok := personFolders[p.ID]; ok {
			ownerPath, rootPath := pair[0], pair[1]
			rel, err := filepath.Rel(rootPath, ownerPath)
			if err == nil && rel != "" && rel != "." {
				p.Folder = filepath.ToSlash(filepath.Join(filepath.Base(rootPath), rel))
			} else {
				p.Folder = filepath.Base(rootPath)
			}
			p.Location = ownerPath
			if de, ok := dirsByPath[PathKey(ownerPath)]; ok {
				if !de.HitEntryLimit && len(de.PhotoCandidates) > 0 {
					candNames := make([]string, len(de.PhotoCandidates))
					for k, c := range de.PhotoCandidates {
						candNames[k] = c.Name
					}
					if detected := detectPersonPhotoFromCandidates(ctx, ownerPath, p.Name, candNames, isOnlineOnly); detected != nil {
						av := detected.ToWire()
						p.Avatar = &av
					}
				}
			} else if detected := DetectPersonPhotoWithLimit(ctx, ownerPath, p.Name, s.maxEntriesBudget(), isOnlineOnly); detected != nil {
				av := detected.ToWire()
				p.Avatar = &av
			}
		}
		for j := range p.Files {
			enrichFile(&p.Files[j], true)
		}
		if s.relateVCFCopies(ctx, p.Files, locationsByID, fullStampsByID, customOnlineHook, isOnlineOnly) {
			checksIncomplete = true
		}
		relateFASTQCompanions(p.Files, locationsByID)
		SummarizePersonSex(p)
	}
	relateVariantSources(lib.People, variantHeaders)
	for i := range lib.Unassigned {
		enrichFile(&lib.Unassigned[i], true)
	}
	if s.relateVCFCopies(ctx, lib.Unassigned, locationsByID, fullStampsByID, customOnlineHook, isOnlineOnly) {
		checksIncomplete = true
	}
	relateFASTQCompanions(lib.Unassigned, locationsByID)

	for i := range lib.Unlisted {
		enrichFile(&lib.Unlisted[i], false)
	}

	if reg != nil && len(reg.Origins) > 0 {
		for fid, orig := range reg.Origins {
			if orig != OriginLab {
				continue
			}
			if p, ok := locationsByID[fid]; ok && p != "" {
				prot.labPathKeys[PathKey(p)] = struct{}{}
			}
			if st, ok := fullStampsByID[fid]; ok {
				if id := fileIdentityFromStamp(st); id.Valid() {
					prot.registryLabIdentities[id.partial()] = struct{}{}
				}
			}
		}
	}

	visOnlyIDs := make(map[string]struct{}, len(visExtras))
	for fid := range visExtras {
		visOnlyIDs[fid] = struct{}{}
	}
	return lib, locationsByID, fullStampsByID, assembledMeta{checksIncomplete: checksIncomplete,
		allOverlays:          allOverlays,
		catalogByFolder:      catalogByFolder,
		unreadableCatalogs:   unreadableCatalogs,
		workspaceStamps:      workspaceStamps,
		personFolders:        personFolders,
		visOnlyIDs:           visOnlyIDs,
		unlistedOwners:       unlistedOwners,
		prot:                 prot,
		provenanceIncomplete: provenanceIncomplete,
		provenanceOnlineOnly: provenanceOnlineOnly,
		externalDeps:         extDeps,
	}, nil
}

func preEnrichFileMap(f LibraryFile) map[string]any {
	m := map[string]any{
		"id":         f.ID,
		"name":       f.Name,
		"kind":       string(f.Kind),
		"size_bytes": f.SizeBytes,
		"status":     string(f.Status),
	}
	if f.Origin != "" {
		m["origin"] = string(f.Origin)
	}
	if f.Folder != "" {
		m["folder"] = f.Folder
	}
	if f.Primary {
		m["primary"] = true
	}
	if f.OwnershipConflict {
		m["ownership_conflict"] = true
	}
	if f.Build != "" {
		m["build"] = f.Build
	}
	if f.Depth != nil {
		m["depth"] = *f.Depth
	}
	if f.DepthEstimated {
		m["depth_estimated"] = true
	}
	if f.Sex != "" {
		m["sex"] = f.Sex
	}
	if f.SexEvidence != nil {
		m["sex_evidence"] = map[string]any{
			"value":      f.SexEvidence.Value,
			"method":     f.SexEvidence.Method,
			"confidence": f.SexEvidence.Confidence,
			"declared":   f.SexEvidence.Declared,
		}
	}
	if f.ObservedSex != nil {
		m["observed_sex"] = map[string]any{
			"value":      f.ObservedSex.Value,
			"method":     f.ObservedSex.Method,
			"confidence": f.ObservedSex.Confidence,
			"declared":   f.ObservedSex.Declared,
		}
	}
	return m
}

func preEnrichPersonMap(p LibraryPerson) map[string]any {
	files := make([]any, len(p.Files))
	for i, f := range p.Files {
		files[i] = preEnrichFileMap(f)
	}
	m := map[string]any{
		"id":    p.ID,
		"name":  p.Name,
		"files": files,
	}
	if p.Note != "" {
		m["note"] = p.Note
	}
	if p.Relationship != "" {
		m["relationship"] = p.Relationship
	}
	if p.FirstTested != "" {
		m["first_tested"] = p.FirstTested
	}
	if p.CatalogUnreadable {
		m["catalog_unreadable"] = true
	}
	return m
}

// computePythonLibraryVersion computes the canonical SHA-256 mutation version hash:
// sha256(encoded_json([id(registry_path), registry.revision, library, stamps])).hexdigest()
func computePythonLibraryVersion(registryPath, registryRevision string, lib *Library, fullStamps map[string]FileStamp) string {
	stamps := make(map[string]any, len(fullStamps))
	for id, stamp := range fullStamps {
		stamps[id] = stamp.reviewTuple()
	}
	people := make([]any, len(lib.People))
	for i, p := range lib.People {
		people[i] = preEnrichPersonMap(p)
	}
	unassigned := make([]any, len(lib.Unassigned))
	for i, f := range lib.Unassigned {
		unassigned[i] = preEnrichFileMap(f)
	}
	unlisted := make([]any, len(lib.Unlisted))
	for i, f := range lib.Unlisted {
		unlisted[i] = preEnrichFileMap(f)
	}
	preLib := map[string]any{
		"people":     people,
		"unassigned": unassigned,
		"unlisted":   unlisted,
		"truncated":  lib.Truncated,
		"version":    "",
	}
	raw := encodePythonCanonicalJSON([]any{
		PathID(registryPath),
		registryRevision,
		preLib,
		stamps,
	})
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func statOptionalRegularFile(path string) (*FileStamp, error) {
	if path == "" {
		return nil, nil
	}
	var out *FileStamp
	scopeErr := dataless.WithoutMaterialization(func() error {
		dirFD, err := confined.OpenDirNoFollow(filepath.Dir(path))
		if err != nil {
			return nil
		}
		defer dirFD.Close()
		meta, err := confined.StatChildNoFollow(dirFD, filepath.Base(path))
		if err != nil || meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly {
			return nil
		}
		st := stampFromMeta(meta)
		out = &st
		return nil
	})
	return out, scopeErr
}

func (s *Service) applyHeaderFactsAndReadiness(
	lf *LibraryFile,
	f cachedFileEntry,
	siblingIndexes map[string]FileStamp,
	normAllowedRoots []string,
	catalogIndexAllowed bool,
	verdicts VariantVerdictsSnapshot,
) (incomplete bool) {
	info := f.Inspected
	incomplete = info.RetryInspection
	if lf.Build == "" && info.Build != "" {
		lf.Build = info.Build
	}
	if info.Ref != "" {
		lf.Ref = info.Ref
	}
	if info.RefSignature != "" {
		lf.RefSignature = info.RefSignature
	}
	if info.Caller != "" {
		lf.Caller = info.Caller
	}
	if info.Kit != "" {
		lf.Kit = info.Kit
	}

	isGenerated := lf.Origin == OriginGenerated || (lf.Origin == "" && lf.Folder != "")

	if lf.Kind == KindFASTQ {
		if !isGenerated && info.FastqUncompressed {
			lf.Readiness = &LibraryReadiness{FastqUncompressed: true}
			lf.Status = StatusNeedsFix
		}
		return
	}

	isVCF := lf.Kind == KindVCF || lf.Kind == KindGVCF
	var readiness LibraryReadiness
	bgzfCopy := false
	vcfSortCopy := false
	sortedCopyInstead := false

	if info.Indexable && !info.Unaligned {
		if idxState := evaluateIndexReadiness(f.Name, lf.Kind, f.Stamp.MtimeNs, siblingIndexes); idxState != "" {
			readiness.Index = idxState
		}
		if !isGenerated && (readiness.Index == "missing" || readiness.Index == "stale") {
			indexRoots := normAllowedRoots
			if catalogIndexAllowed {
				indexRoots = append(append([]string(nil), normAllowedRoots...), filepath.Dir(f.Path))
			}
			if blocker := indexAccessProblem(f.Path, lf.Kind, indexRoots); blocker != "" {
				readiness.IndexBlocker = blocker
			}
		}
	}

	if !isGenerated && !info.Unaligned {
		switch {
		case info.VariantProblem != "":
			readiness.VariantProblem = info.VariantProblem
			lf.Status = StatusNeedsFix

		case isVCF && info.Indexable && info.BGZFEOFMissing:
			if cached, ok := verdicts.Lookup(f.Path, f.Stamp); ok {
				readiness.VariantProblem = cached.Message
			} else {
				readiness.VariantProblem = unverifiedEOFMsg
				readiness.VariantCheckPending = true
			}
			lf.Status = StatusNeedsFix

		case isVCF && info.Indexable && (readiness.Index == "missing" || readiness.Index == "stale"):
			orderProblem, ok := s.cache.getVCFOrder(f.Path, f.Stamp)
			if !ok {
				observedAtNs := s.observationNs()
				var completed bool
				orderProblem, completed = s.checkVCFOrder(f.Path, f.Stamp, true)
				if !completed {
					incomplete = true
				}
				if completed {
					s.cache.putVCFOrder(f.Path, f.Stamp, orderProblem, observedAtNs)
				}
			}
			if orderProblem == unsortedVCFMessage {
				vcfSortCopy = applyVCFSortReadiness(&readiness, f.Path, normAllowedRoots)
			} else if orderProblem != "" {
				readiness.IndexBlocker = orderProblem
			}

		case isVCF && !info.Indexable:
			if info.PlainVCF {
				readiness.PlainVCF = true
			}
			namedCopy := hasVCFCopySuffix(f.Name)
			orderProblem := ""
			if info.PlainVCFHeader || info.GzipCopyState == gzipCopyOK {
				orderProblem = info.VCFOrderProblem
			}
			switch {
			case orderProblem == unsortedVCFMessage:
				vcfSortCopy = applyVCFSortReadiness(&readiness, f.Path, normAllowedRoots)
			case orderProblem != "":
				readiness.IndexBlocker = orderProblem
			case namedCopy && (info.PlainVCFHeader || info.GzipCopyState == gzipCopyOK || info.GzipCopyState == gzipCopyDeferred):
				dest := vcfCopyDestination(f.Path)
				if !pathAllowedInRoots(filepath.Dir(f.Path), normAllowedRoots) {
					bgzfCopy = true
					readiness.IndexBlocker = notBGZFMessage
				} else {
					allAllowed := pathAllowedInRoots(dest, normAllowedRoots)
					if allAllowed {
						for _, comp := range vcfCopyCompanions(dest) {
							if !pathAllowedInRoots(comp, normAllowedRoots) {
								allAllowed = false
								break
							}
						}
					}
					if !allAllowed {
						readiness.IndexBlocker = "The compressed copy's location isn't allowed for writes by this app."
					} else if conflict := vcfCopyConflict(dest); conflict != "" {
						sortedCopyInstead = applyVCFCopyConflictReadiness(&readiness, f.Path, conflict, normAllowedRoots)
					} else if !isDirWritable(filepath.Dir(dest)) {
						readiness.IndexBlocker = "The file's folder isn't writable."
					} else {
						readiness.QuickCompress = true
					}
				}
			case info.PlainVCFHeader || info.GzipCopyState == gzipCopyOK:
				bgzfCopy = true
				readiness.IndexBlocker = notBGZFMessage
			case info.GzipCopyState == gzipCopyTruncated:
				readiness.VariantProblem = gzipTruncatedMsg
				lf.Status = StatusNeedsFix
			case info.GzipCopyState == gzipCopyDeferred:
				readiness.IndexBlocker = "This gzip VCF can be checked and converted to BGZF in a job."
			default:
				readiness.IndexBlocker = "The gzip stream's integrity could not be verified by the bounded repair check."
			}
		}
	}

	if info.CoordinateSorted != nil && !info.Unaligned {
		v := *info.CoordinateSorted
		readiness.CoordinateSorted = &v
	}

	// Build offline repair hints for desktop detailed reads (stripped by RedactForSummary / RedactForRemote).
	if lf.Location != "" && !isGenerated && !info.Unaligned && pathAllowedInRoots(f.Path, normAllowedRoots) {
		var repairs []any
		if readiness.VariantProblem == "" {
			switch {
			case (lf.Kind == KindBAM || lf.Kind == KindCRAM) &&
				info.CoordinateSorted != nil && !*info.CoordinateSorted &&
				info.HasContigs && info.AlignmentTrailerOK:
				repairs = append(repairs, makeRepairHint("reads/sort", f.Path, map[string]any{"input": f.Path}))
			case readiness.QuickSort:
				repairs = append(repairs, makeRepairHint("vcf/sort", f.Path, map[string]any{"input": f.Path, "new_copy": true}))
			case vcfSortCopy:
				repairs = append(repairs, makeRepairHint("vcf/sort", f.Path, map[string]any{"input": f.Path, "new_copy": false}))
			case readiness.QuickCompress:
				repairs = append(repairs, makeRepairHint("vcf/compress", f.Path, map[string]any{"input": f.Path, "new_copy": true}))
			case sortedCopyInstead:
				repairs = append(repairs, makeRepairHint("vcf/sort", f.Path, map[string]any{"input": f.Path, "new_copy": true}))
			case bgzfCopy:
				repairs = append(repairs, makeRepairHint("vcf/compress", f.Path, map[string]any{"input": f.Path, "new_copy": false}))
			case (readiness.Index == "missing" || readiness.Index == "stale") &&
				(isVCF || (info.CoordinateSorted != nil && *info.CoordinateSorted)) &&
				(readiness.CoordinateSorted == nil || *readiness.CoordinateSorted):
				if readiness.IndexBlocker == "" {
					if isVCF && info.Indexable && !info.BGZFEOFMissing {
						repairs = append(repairs, makeRepairHint("vcf/index", f.Path, map[string]any{"input": f.Path}))
					} else if (lf.Kind == KindBAM || lf.Kind == KindCRAM) && info.AlignmentTrailerOK {
						repairs = append(repairs, makeRepairHint("reads/index", f.Path, map[string]any{"input": f.Path}))
					}
				}
			}
		}
		if len(repairs) > 0 {
			readiness.Repairs = repairs
		}
	}

	if readiness.Index != "" ||
		readiness.IndexBlocker != "" ||
		readiness.VariantProblem != "" ||
		readiness.VariantCheckPending ||
		readiness.PlainVCF ||
		readiness.QuickCompress ||
		readiness.QuickSort ||
		readiness.FastqUncompressed ||
		readiness.CoordinateSorted != nil ||
		len(readiness.Repairs) > 0 ||
		len(readiness.PossibleSources) > 0 {
		lf.Readiness = &readiness
	}
	return
}

func applyPrimaryMarks(person *LibraryPerson, ov *MyGenomesEntry, reg *RegistryFile, locations map[string]string) {
	byID := make(map[string]int, len(person.Files))
	byPathKey := make(map[string]string, len(person.Files))
	for i, f := range person.Files {
		byID[f.ID] = i
		if loc, ok := locations[f.ID]; ok {
			byPathKey[PathKey(loc)] = f.ID
		}
	}

	chosen := make(map[string]string)
	if ov != nil {
		for pk, slot := range ov.PrimaryByPathKey {
			if fid, ok := byPathKey[pk]; ok {
				chosen[slot] = fid
			}
		}
	}
	if reg != nil {
		if edit, ok := reg.People[person.ID]; ok {
			readPaths, hasReads, conflict := registryReadOverride(entryReadPaths(ov), edit.Primary, locations)
			if conflict {
				person.ReadDefaultsUnresolved = true
			}
			if hasReads && !conflict {
				for _, slot := range readSlotNames {
					delete(chosen, slot)
					if fid := byPathKey[PathKey(readPaths[slot])]; fid != "" {
						chosen[slot] = fid
					}
				}
			}
			for slot, fid := range edit.Primary {
				if isReadSlot(slot) {
					continue
				}
				if fid == "" {
					delete(chosen, slot)
				} else if _, ok := byID[fid]; ok {
					chosen[slot] = fid
				}
			}
		}
		for _, visibility := range reg.Visibility {
			if !visibility.Hidden && visibility.Primary != nil && visibility.Primary.PersonID == person.ID {
				for _, slot := range visibility.Primary.Slots {
					if isReadSlot(slot) {
						person.ReadDefaultsUnresolved = true
					}
				}
			}
		}
	}

	for _, fid := range chosen {
		if idx, ok := byID[fid]; ok {
			person.Files[idx].Primary = true
		}
	}
}

// vcfCopyDestination matches core/vcf_repair.py:copy_destination().
func vcfCopyDestination(path string) string {
	dir := filepath.Dir(path)
	name := filepath.Base(path)
	lower := strings.ToLower(name)
	for _, suffix := range []string{".vcf.gz", ".vcf.bgz"} {
		if strings.HasSuffix(lower, suffix) {
			return filepath.Join(dir, name[:len(name)-len(suffix)]+"_bgzf.vcf.gz")
		}
	}
	return filepath.Join(dir, name+".gz")
}

// relateVCFCopies pairs a plain VCF with a ready, indexable BGZF copy ONLY after a
// bounded byte-for-byte equivalence verification.
func (s *Service) relateVCFCopies(
	ctx context.Context,
	files []LibraryFile,
	locations map[string]string,
	stamps map[string]FileStamp,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (incomplete bool) {
	if len(files) < 2 {
		return
	}
	copies := make(map[string]int, len(files))
	for i, f := range files {
		if (f.Kind != KindVCF && f.Kind != KindGVCF) || f.Status != StatusReady || f.OnlineOnly {
			continue
		}
		if f.Readiness == nil || (f.Readiness.Index != "present" && f.Readiness.Index != "missing") {
			continue
		}
		if loc := locations[f.ID]; loc != "" {
			copies[loc] = i
		}
	}
	if len(copies) == 0 {
		return
	}

	for i := range files {
		source := &files[i]
		if source.Status == StatusOnlineOnly || source.OnlineOnly {
			continue
		}
		if source.Readiness == nil || !source.Readiness.PlainVCF {
			continue
		}
		// An identical copy of an unsorted VCF is unsorted too; keep the sort repair (#2888).
		if sorted := source.Readiness.CoordinateSorted; sorted != nil && !*sorted {
			continue
		}
		srcPath := locations[source.ID]
		if srcPath == "" {
			continue
		}
		destPath := vcfCopyDestination(srcPath)
		copyIdx, ok := copies[destPath]
		if !ok || copyIdx == i {
			continue
		}
		copyFile := &files[copyIdx]
		srcStamp := stamps[source.ID]
		copyStamp := stamps[copyFile.ID]
		if srcStamp.Size <= 0 || srcStamp.Size > vcfCopyMaxBytes ||
			copyStamp.Size <= 0 || copyStamp.Size > vcfCopyMaxCompressedBytes {
			continue
		}

		cacheKey := vcfCopyCacheKey{
			SourcePath:  srcPath,
			SourceStamp: srcStamp,
			CopyPath:    destPath,
			CopyStamp:   copyStamp,
		}
		same, cached := s.cache.getVCFCopy(cacheKey)
		if !cached {
			observedAtNs := s.observationNs()
			var completed bool
			same, completed = s.compareVCFCopy(ctx, srcPath, destPath, srcStamp, copyStamp, customOnlineHook, isOnlineOnly)
			if !completed {
				incomplete = true
			}
			if completed {
				s.cache.putVCFCopy(cacheKey, same, observedAtNs)
			}
		}
		if same {
			markVCFCovered(source, copyFile.ID)
		}
	}
	return
}

func compareLocalVCFCopy(
	ctx context.Context,
	srcPath, copyPath string,
	srcStamp, copyStamp FileStamp,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (bool, bool) {
	if filepath.Dir(srcPath) != filepath.Dir(copyPath) {
		return false, false
	}
	dirPath := filepath.Dir(srcPath)
	srcName := filepath.Base(srcPath)
	copyName := filepath.Base(copyPath)

	same, completed := false, false
	policyErr := dataless.WithoutMaterialization(func() error {
		dirFD, err := confined.OpenDirNoFollow(dirPath)
		if err != nil {
			return nil
		}
		defer dirFD.Close()

		srcPre, err := confined.StatChildNoFollow(dirFD, srcName)
		if err != nil || srcPre.IsSymlink || !srcPre.IsRegular || srcPre.IsOnlineOnly || stampFromMeta(srcPre) != srcStamp {
			return nil
		}
		copyPre, err := confined.StatChildNoFollow(dirFD, copyName)
		if err != nil || copyPre.IsSymlink || !copyPre.IsRegular || copyPre.IsOnlineOnly || stampFromMeta(copyPre) != copyStamp {
			return nil
		}
		if customOnlineHook || runtime.GOOS == "windows" {
			if o, oerr := isOnlineOnly(ctx, srcPath); oerr != nil || o {
				return nil
			}
			if o, oerr := isOnlineOnly(ctx, copyPath); oerr != nil || o {
				return nil
			}
		}

		srcF, err := confined.OpenChildFileNoFollow(dirFD, srcName, false)
		if err != nil {
			return nil
		}
		defer srcF.Close()

		copyF, err := confined.OpenChildFileNoFollow(dirFD, copyName, false)
		if err != nil {
			return nil
		}
		defer copyF.Close()

		srcHMeta, err := confined.FileHandleMeta(srcF)
		if err != nil || !srcHMeta.IsRegular || srcHMeta.IsOnlineOnly || stampFromMeta(srcHMeta) != srcStamp {
			return nil
		}
		copyHMeta, err := confined.FileHandleMeta(copyF)
		if err != nil || !copyHMeta.IsRegular || copyHMeta.IsOnlineOnly || stampFromMeta(copyHMeta) != copyStamp {
			return nil
		}

		gz, err := gzip.NewReader(io.LimitReader(copyF, vcfCopyMaxCompressedBytes+1))
		if err != nil {
			completed = gzipFormatError(err)
			return nil
		}
		defer gz.Close()

		remaining := srcStamp.Size
		leftBuf := make([]byte, vcfCopyCompareChunk)
		rightBuf := make([]byte, vcfCopyCompareChunk)
		for remaining > 0 {
			if ctx.Err() != nil {
				return nil
			}
			want := int64(vcfCopyCompareChunk)
			if remaining < want {
				want = remaining
			}
			nLeft, lerr := io.ReadFull(srcF, leftBuf[:want])
			if lerr != nil || int64(nLeft) != want {
				return nil
			}
			nRight, rerr := io.ReadFull(gz, rightBuf[:want])
			if rerr != nil || nRight != nLeft {
				completed = gzipFormatError(rerr)
				return nil
			}
			if !bytes.Equal(leftBuf[:nLeft], rightBuf[:nRight]) {
				completed = true
				return nil
			}
			remaining -= int64(nLeft)
		}

		// Both streams must be at exact EOF.
		var extra [1]byte
		if n, lerr := srcF.Read(extra[:]); n != 0 || !errors.Is(lerr, io.EOF) {
			return nil
		}
		if n, rerr := gz.Read(extra[:]); n != 0 || !errors.Is(rerr, io.EOF) {
			completed = rerr == nil || gzipFormatError(rerr)
			return nil
		}

		// Re-verify open handle stamps after comparison to catch concurrent modification.
		srcAfter, err := confined.FileHandleMeta(srcF)
		if err != nil || stampFromMeta(srcAfter) != srcStamp {
			return nil
		}
		copyAfter, err := confined.FileHandleMeta(copyF)
		if err != nil || stampFromMeta(copyAfter) != copyStamp {
			return nil
		}

		same, completed = true, true
		return nil
	})
	return same, completed && policyErr == nil && ctx.Err() == nil
}

// relateFASTQCompanions links paired R1/R2 FASTQ mates within the same directory (internal metadata).
func relateFASTQCompanions(files []LibraryFile, locations map[string]string) {
	if len(files) < 2 {
		return
	}
	type familyKey struct{ dir, family, extension string }
	groups := make(map[familyKey][]int)
	repeats := numericRepeatGroups{}
	for i, f := range files {
		loc := locations[f.ID]
		if f.Kind != KindFASTQ || loc == "" {
			continue
		}
		role, family, ext := readNameParts(f.Name)
		if role != "r1" && role != "r2" {
			continue
		}
		key := familyKey{filepath.Dir(loc), family, ext}
		repeats.add(i, key.dir, family, role, ext)
		groups[key] = append(groups[key], i)
	}
	for i, j := range repeats.mates() {
		files[i].CompanionIDs = append(files[i].CompanionIDs, files[j].ID)
		files[j].CompanionIDs = append(files[j].CompanionIDs, files[i].ID)
	}
	for _, indices := range groups {
		if len(indices) != 2 {
			continue
		}
		a, b := &files[indices[0]], &files[indices[1]]
		mate, ok := fastqMateCandidate(strings.ToLower(a.Name))
		if !ok || mate != strings.ToLower(b.Name) {
			continue
		}
		a.CompanionIDs = append(a.CompanionIDs, b.ID)
		b.CompanionIDs = append(b.CompanionIDs, a.ID)
	}
}

func fastqMateCandidate(lowerName string) (string, bool) {
	role, family, extension := readNameParts(lowerName)
	if role != "r1" && role != "r2" {
		return "", false
	}
	stem := strings.TrimSuffix(lowerName, extension)
	mate := byte('2')
	if role == "r2" {
		mate = '1'
	}
	candidate := []byte(stem)
	// Only the digits folded by the shared parser change (literal '#' stays).
	for i := range stem {
		if family[i] == '#' && stem[i] != '#' {
			candidate[i] = mate
		}
	}
	return string(candidate) + extension, true
}

func isIndexSidecarName(name string) bool {
	lower := strings.ToLower(name)
	for _, sfx := range []string{".bai", ".crai", ".csi", ".tbi", ".fai", ".gzi", ".idx"} {
		if strings.HasSuffix(lower, sfx) {
			return true
		}
	}
	return false
}

func hasUnownedProcessingSegment(folder, root string) bool {
	if UnownedProcessingFolder(filepath.Base(root)) {
		return true
	}
	rel, err := filepath.Rel(root, folder)
	if err != nil || rel == "." {
		return false
	}
	for _, seg := range strings.Split(filepath.ToSlash(rel), "/") {
		if UnownedProcessingFolder(seg) {
			return true
		}
	}
	return false
}

func stampFromMeta(m confined.FileMeta) FileStamp {
	return FileStamp{
		Dev:               m.Dev,
		Ino:               m.Ino,
		Ino128:            m.Ino128,
		Ino128Unavailable: m.Ino128Unavailable,
		Size:              m.Size,
		MtimeNs:           m.MtimeNs,
		CtimeNs:           m.CtimeNs,
		BirthTimeNs:       m.BirthTimeNs,
	}
}

// ErrInvalidRoot indicates an invalid or unresolvable root directory.
var ErrInvalidRoot = errors.New("invalid library root")

func retrySavedProbe(err error) bool {
	return err != nil && !errors.Is(err, os.ErrNotExist) && !errors.Is(err, syscall.ENOTDIR) && !errors.Is(err, confined.ErrSymlink) && !errors.Is(err, confined.ErrOutsideRoot)
}

// Missing targets and refused links are stale saved locations, not unreadable folders.
func savedProbeError(err error) error {
	if !retrySavedProbe(err) {
		return nil
	}
	if ae, ok := AsAPIError(err); ok && (ae.Code == "not_found" || (ae.Code == "path_not_allowed" && ae.cause == nil)) {
		return nil
	}
	return err
}
