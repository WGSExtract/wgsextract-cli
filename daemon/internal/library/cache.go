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
	SnapshotHits      int64
	SnapshotMisses    int64
	DirCacheHits      int64
	DirCacheMisses    int64
	HeaderCacheHits   int64
	HeaderCacheMisses int64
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

type scanCache struct {
	mu                 sync.Mutex
	dirs               map[string]*cachedDirEntry
	headers            map[headerCacheKey]inspectedFile
	fingerprints       map[headerCacheKey]string
	browseFPs          map[headerCacheKey]string
	vcfCopies          map[vcfCopyCacheKey]bool
	vcfOrders          map[headerCacheKey]string
	lastSnapshot       *Library
	lastLocations      map[string]string
	lastStamps         map[string]FileStamp
	lastExternalDeps   []externalDepCheck
	lastRoots          []string
	lastMyGenomesRoot  string
	lastRegistryPath   string
	lastRegistryStatus RegistryReadStatus
	lastRegistryStamp  *FileStamp
	lastVerdictsStamp  *FileStamp
	lastJobEpoch       uint64
	lastHasCoverage    bool
	lastHasSex         bool
	invalidationGen    uint64
	lastBuiltGen       uint64
	stats              CacheStats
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

func (c *scanCache) invalidate() uint64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.invalidationGen++
	c.lastSnapshot = nil
	c.lastLocations = nil
	c.lastStamps = nil
	// Drop directory listings so the next scan re-lists directories, while retaining
	// per-(path, FileStamp) content caches so unchanged files never re-read headers/content.
	clear(c.dirs)
	return c.invalidationGen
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
	defer c.mu.Unlock()
	c.stats.HeaderCacheMisses++
	if len(c.headers) >= maxHeaderCacheEntries {
		clear(c.headers)
	}
	c.headers[headerCacheKey{Path: path, Stamp: stamp}] = info
}

func (c *scanCache) getFingerprint(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.fingerprints[headerCacheKey{Path: path, Stamp: stamp}]
	return v, ok
}

func (c *scanCache) putFingerprint(path string, stamp FileStamp, fp string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.fingerprints) >= maxFPCacheEntries {
		clear(c.fingerprints)
	}
	c.fingerprints[headerCacheKey{Path: path, Stamp: stamp}] = fp
}

func (c *scanCache) getBrowseFP(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.browseFPs[headerCacheKey{Path: path, Stamp: stamp}]
	return v, ok
}

func (c *scanCache) putBrowseFP(path string, stamp FileStamp, fp string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.browseFPs) >= maxBrowseFPCacheEntries {
		clear(c.browseFPs)
	}
	c.browseFPs[headerCacheKey{Path: path, Stamp: stamp}] = fp
}

func (c *scanCache) getVCFCopy(key vcfCopyCacheKey) (bool, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.vcfCopies[key]
	return v, ok
}

func (c *scanCache) putVCFCopy(key vcfCopyCacheKey, same bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.vcfCopies) >= maxVCFCopyCacheEntries {
		clear(c.vcfCopies)
	}
	c.vcfCopies[key] = same
}

func (c *scanCache) getVCFOrder(path string, stamp FileStamp) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	v, ok := c.vcfOrders[headerCacheKey{Path: path, Stamp: stamp}]
	return v, ok
}

func (c *scanCache) putVCFOrder(path string, stamp FileStamp, problem string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.vcfOrders) >= maxVCFCopyCacheEntries {
		clear(c.vcfOrders)
	}
	c.vcfOrders[headerCacheKey{Path: path, Stamp: stamp}] = problem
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
