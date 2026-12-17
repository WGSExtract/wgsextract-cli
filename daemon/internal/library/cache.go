package library

import (
	"sync"
)

const (
	maxHeaderCacheEntries   = 8192
	maxFPCacheEntries       = 2048
	maxBrowseFPCacheEntries = 4096
	maxVCFCopyCacheEntries  = 256
)

type headerCacheKey struct {
	Path  string
	Stamp FileStamp
}

type vcfCopyCacheKey struct {
	SourcePath  string
	SourceStamp FileStamp
	CopyPath    string
	CopyStamp   FileStamp
}

// CacheStats exposes scanner cache telemetry for diagnostics and tests.
type CacheStats struct {
	SnapshotHits           int64
	SnapshotMisses         int64
	StaleSnapshotHits      int64
	FileResolveHits        int64
	CoalescedScans         int64
	DirCacheHits           int64
	DirCacheMisses         int64
	HeaderCacheHits        int64
	HeaderCacheMisses      int64
	FingerprintCacheHits   int64
	FingerprintCacheMisses int64
}

type cachedFileEntry struct {
	Name        string
	Path        string
	Stamp       FileStamp
	OnlineOnly  bool
	Inspected   inspectedFile
	Fingerprint string
}

type cachedPhotoCandidate struct {
	Name  string
	Stamp FileStamp
}

type cachedDirEntry struct {
	Path               string
	Root               string
	Stamp              FileStamp
	Subdirs            []string
	Files              []cachedFileEntry
	PhotoCandidates    []cachedPhotoCandidate
	IndexFiles         map[string]FileStamp
	RejectedCandidates map[string]FileStamp
	HasWorkspace       bool
	WorkspaceStamp     FileStamp
	Workspace          *SampleWorkspace
	HasCatalog         bool
	CatalogStamp       FileStamp
	Catalog            CatalogReadResult
	EntryCount         int
	HitEntryLimit      bool
	IsRefFolder        bool
}

type externalDepCheck struct {
	Path        string
	Exists      bool
	OnlineOnly  bool
	Stamp       FileStamp
	IsAlias     bool
	AliasRoot   string
	AliasRel    string
	AliasTarget string
}

// publishedFileStamp is an immutable snapshot of one scanned genomic file's validation
// metadata recorded when a full snapshot is published.
type publishedFileStamp struct {
	Name       string
	Path       string
	Stamp      FileStamp
	OnlineOnly bool
}

// publishedDirStamp is an immutable snapshot of one scanned directory's validation
// metadata recorded when a full snapshot is published. Both fast-path file resolution
// and locked snapshot reuse validate against publishedSnapshot.dirs rather than live
// mutable scanCache.dirs.
type publishedDirStamp struct {
	Path               string
	Stamp              FileStamp
	Subdirs            []string
	Files              []publishedFileStamp
	PhotoCandidates    []cachedPhotoCandidate
	IndexFiles         map[string]FileStamp
	RejectedCandidates map[string]FileStamp
	HasWorkspace       bool
	WorkspaceStamp     FileStamp
	WorkspaceOnline    bool
	HasCatalog         bool
	CatalogStamp       FileStamp
	CatalogOnline      bool
	HitEntryLimit      bool
	IsRefFolder        bool
}

// publishedSnapshot bundles a published Library snapshot with its immutable lookup and
// validation metadata so concurrent or cancelled scans cannot mix generations.
type publishedSnapshot struct {
	publishGen   uint64
	builtGen     uint64
	snapshot     *Library
	locations    map[string]string
	stamps       map[string]FileStamp
	externalDeps []externalDepCheck
	scope        snapshotScopeFingerprint
	dirs         map[string]publishedDirStamp
	truncated    bool
}

type scanCache struct {
	mu                       sync.Mutex
	dirs                     map[string]*cachedDirEntry
	headers                  map[headerCacheKey]inspectedFile
	fingerprints             map[headerCacheKey]string
	browseFPs                map[headerCacheKey]string
	vcfCopies                map[vcfCopyCacheKey]bool
	vcfOrders                map[headerCacheKey]string
	lastSnapshot             *Library
	lastDesktopSnapshot      *Library
	lastLocations            map[string]string
	lastStamps               map[string]FileStamp
	lastExternalDeps         []externalDepCheck
	lastScope                snapshotScopeFingerprint
	lastJobEpoch             uint64
	lastEnrichment           scanEnrichmentMask
	published                *publishedSnapshot
	publishGen               uint64
	warmSnapshot             *Library
	warmScope                snapshotScopeFingerprint
	warmHasDesktopSelections bool
	warmEnrichment           scanEnrichmentMask
	invalidationGen          uint64
	lastBuiltGen             uint64
	dirty                    bool
	dirtySeq                 uint64
	onDirty                  func()
	stats                    CacheStats
}

func newScanCache() *scanCache {
	return &scanCache{
		dirs:         make(map[string]*cachedDirEntry),
		headers:      make(map[headerCacheKey]inspectedFile),
		fingerprints: make(map[headerCacheKey]string),
		browseFPs:    make(map[headerCacheKey]string),
		vcfCopies:    make(map[vcfCopyCacheKey]bool),
		vcfOrders:    make(map[headerCacheKey]string),
	}
}

func (c *scanCache) currentGen() uint64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.invalidationGen
}

func (c *scanCache) notifyDirty(cb func()) {
	if cb != nil {
		cb()
	}
}

func (c *scanCache) markDirtyLocked() func() {
	c.dirty = true
	c.dirtySeq++
	return c.onDirty
}

func (c *scanCache) markDirty() {
	c.mu.Lock()
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) isDirty() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.dirty
}

func (c *scanCache) invalidate() uint64 {
	c.mu.Lock()
	c.invalidationGen++
	c.publishGen++
	hadSnap := c.lastSnapshot != nil || c.lastDesktopSnapshot != nil || c.warmSnapshot != nil || c.published != nil
	c.lastSnapshot = nil
	c.lastDesktopSnapshot = nil
	c.lastLocations = nil
	c.lastStamps = nil
	c.lastExternalDeps = nil
	c.lastScope = snapshotScopeFingerprint{}
	c.lastEnrichment = 0
	c.published = nil
	c.warmSnapshot = nil
	c.warmScope = snapshotScopeFingerprint{}
	c.warmHasDesktopSelections = false
	c.warmEnrichment = 0
	// Drop directory listings so the next scan re-lists directories, while retaining
	// per-(path, FileStamp) content caches so unchanged files never re-read headers/content.
	clear(c.dirs)
	gen := c.invalidationGen
	var cb func()
	if hadSnap {
		cb = c.markDirtyLocked()
	}
	c.mu.Unlock()
	c.notifyDirty(cb)
	return gen
}

// clearSnapshotsIfGen discards any published/reusable snapshot for expectedGen without
// clearing per-directory or per-file content caches. Called whenever a scan mutates
// scanCache.dirs and exits without publishing a replacement snapshot (e.g. cancellation)
// so stale visibility can never be revived.
func (c *scanCache) clearSnapshotsIfGen(expectedGen uint64) {
	c.mu.Lock()
	if c.invalidationGen != expectedGen {
		c.mu.Unlock()
		return
	}
	c.publishGen++
	hadSnap := c.lastSnapshot != nil || c.lastDesktopSnapshot != nil || c.warmSnapshot != nil || c.published != nil
	c.lastSnapshot = nil
	c.lastDesktopSnapshot = nil
	c.lastLocations = nil
	c.lastStamps = nil
	c.lastExternalDeps = nil
	c.lastScope = snapshotScopeFingerprint{}
	c.lastEnrichment = 0
	c.published = nil
	c.warmSnapshot = nil
	c.warmScope = snapshotScopeFingerprint{}
	c.warmHasDesktopSelections = false
	c.warmEnrichment = 0
	var cb func()
	if hadSnap {
		cb = c.markDirtyLocked()
	}
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) getHeader(path string, stamp FileStamp) (inspectedFile, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.headers[headerCacheKey{Path: path, Stamp: stamp}]
	if ok {
		c.stats.HeaderCacheHits++
	}
	return v, ok
}

func (c *scanCache) putHeader(path string, stamp FileStamp, info inspectedFile) {
	c.mu.Lock()
	c.stats.HeaderCacheMisses++
	if len(c.headers) >= maxHeaderCacheEntries {
		clear(c.headers)
	}
	c.headers[headerCacheKey{Path: path, Stamp: stamp}] = info
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) getFingerprint(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.fingerprints[headerCacheKey{Path: path, Stamp: stamp}]
	if ok {
		c.stats.FingerprintCacheHits++
	}
	return v, ok
}

func (c *scanCache) putFingerprint(path string, stamp FileStamp, fp string) {
	c.mu.Lock()
	c.stats.FingerprintCacheMisses++
	if len(c.fingerprints) >= maxFPCacheEntries {
		clear(c.fingerprints)
	}
	c.fingerprints[headerCacheKey{Path: path, Stamp: stamp}] = fp
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) getBrowseFP(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.browseFPs[headerCacheKey{Path: path, Stamp: stamp}]
	return v, ok
}

func (c *scanCache) putBrowseFP(path string, stamp FileStamp, fp string) {
	c.mu.Lock()
	if len(c.browseFPs) >= maxBrowseFPCacheEntries {
		clear(c.browseFPs)
	}
	c.browseFPs[headerCacheKey{Path: path, Stamp: stamp}] = fp
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) getVCFCopy(key vcfCopyCacheKey) (bool, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.vcfCopies[key]
	return v, ok
}

func (c *scanCache) putVCFCopy(key vcfCopyCacheKey, same bool) {
	c.mu.Lock()
	if len(c.vcfCopies) >= maxVCFCopyCacheEntries {
		clear(c.vcfCopies)
	}
	c.vcfCopies[key] = same
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) getVCFOrder(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.vcfOrders[headerCacheKey{Path: path, Stamp: stamp}]
	return v, ok
}

func (c *scanCache) putVCFOrder(path string, stamp FileStamp, problem string) {
	c.mu.Lock()
	if len(c.vcfOrders) >= maxVCFCopyCacheEntries {
		clear(c.vcfOrders)
	}
	c.vcfOrders[headerCacheKey{Path: path, Stamp: stamp}] = problem
	cb := c.markDirtyLocked()
	c.mu.Unlock()
	c.notifyDirty(cb)
}

func (c *scanCache) snapshotStats() CacheStats {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.stats
}

func sameStringSlice(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func sameOptionalStamp(a, b *FileStamp) bool {
	if a == nil && b == nil {
		return true
	}
	if a == nil || b == nil {
		return false
	}
	return *a == *b
}

func sameDirStamp(a, b FileStamp) bool {
	return a.Dev == b.Dev && a.Ino == b.Ino && a.MtimeNs == b.MtimeNs && a.CtimeNs == b.CtimeNs
}
