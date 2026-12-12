package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// Options configures a native Go library Scanner/Service.
type Options struct {
	// AllowedRoots specifies the host root directories allowed to be scanned.
	AllowedRoots []string
	// MyGenomesRoot optionally specifies the My Genomes root directory.
	MyGenomesRoot string
	// RegistryPath optionally points to library.json for read-only overlay of edits/visibility/origins.
	RegistryPath string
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
	// IsOnlineOnlyPath optionally overrides platform cloud-offline detection (useful in tests).
	IsOnlineOnlyPath func(context.Context, string) (bool, error)
}

// SnapshotOptions selects projection, redaction, and invalidation inputs for a Snapshot call.
type SnapshotOptions struct {
	// IncludeUnlisted includes unlisted files and absolute desktop locations/generations.
	// Ignored whenever RedactRemote is true.
	IncludeUnlisted bool
	// RedactRemote strips ALL raw host filesystem paths, folder roots, selections, and unlisted items.
	RedactRemote bool
	// JobEpoch tracks the native JobManager completion generation so job finishes invalidate immediately.
	JobEpoch uint64
}

// Service provides confined, cloud-safe, stat-cached library scanning and My Genomes grouping.
type Service struct {
	cfgMu  sync.RWMutex
	opts   Options
	scanMu sync.Mutex
	cache  *scanCache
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
	opts.ReferenceRoots = append([]string(nil), opts.ReferenceRoots...)
	return &Service{
		opts:  opts,
		cache: newScanCache(),
	}
}

// SetAllowedRoots replaces the configured allowed roots and immediately invalidates the cache.
func (s *Service) SetAllowedRoots(roots []string) {
	s.cfgMu.Lock()
	s.opts.AllowedRoots = append([]string(nil), roots...)
	s.cfgMu.Unlock()
	s.cache.invalidate()
}

// AllowedRoots returns a copy of the configured allowed roots.
func (s *Service) AllowedRoots() []string {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	return append([]string(nil), s.opts.AllowedRoots...)
}

// Invalidate clears the cached snapshot and directory listings so the next Snapshot re-walks disk
// (per-file header cache keyed by path+FileStamp stays valid for unchanged files).
func (s *Service) Invalidate() {
	s.cache.invalidate()
}

// Stats returns cache hit/miss counters for telemetry and tests.
func (s *Service) Stats() CacheStats {
	return s.cache.snapshotStats()
}

func (s *Service) snapshotConfig() Options {
	s.cfgMu.RLock()
	defer s.cfgMu.RUnlock()
	cp := s.opts
	cp.AllowedRoots = append([]string(nil), s.opts.AllowedRoots...)
	cp.ReferenceRoots = append([]string(nil), s.opts.ReferenceRoots...)
	return cp
}

// Snapshot returns a consistent Library inventory for the configured allowed roots.
func (s *Service) Snapshot(ctx context.Context, snapOpts SnapshotOptions) (*Library, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	s.scanMu.Lock()
	defer s.scanMu.Unlock()

	opts := s.snapshotConfig()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	canonRoots := canonicalizeRoots(opts.AllowedRoots)
	canonRefRoots := canonicalizeRoots(opts.ReferenceRoots)
	canonMG := ""
	if strings.TrimSpace(opts.MyGenomesRoot) != "" && !IsNetworkPath(opts.MyGenomesRoot) {
		if r, err := confined.CanonicalRoot(opts.MyGenomesRoot); err == nil {
			canonMG = r
		}
	}

	// Read optional library.json stamp for cache validation.
	var reg *RegistryFile
	var regStamp *FileStamp
	if strings.TrimSpace(opts.RegistryPath) != "" {
		reg, regStamp = ReadRegistryFile(ctx, opts.RegistryPath, isOnlineOnly)
	}

	s.cache.mu.Lock()
	curInvGen := s.cache.invalidationGen
	canFastCheck := s.cache.lastSnapshot != nil &&
		s.cache.lastBuiltGen == curInvGen &&
		s.cache.lastJobEpoch == snapOpts.JobEpoch &&
		sameStringSlice(s.cache.lastRoots, canonRoots) &&
		s.cache.lastMyGenomesRoot == canonMG &&
		s.cache.lastRegistryPath == opts.RegistryPath &&
		sameOptionalStamp(s.cache.lastRegistryStamp, regStamp)
	s.cache.mu.Unlock()

	if canFastCheck {
		if s.validateCachedTree(ctx, canonRoots, opts.Workers, opts.IsOnlineOnlyPath != nil, isOnlineOnly) {
			s.cache.mu.Lock()
			s.cache.stats.SnapshotHits++
			cached := s.cache.lastSnapshot
			s.cache.mu.Unlock()
			return projectSnapshot(cached, snapOpts), nil
		}
	}

	s.cache.mu.Lock()
	s.cache.stats.SnapshotMisses++
	s.cache.mu.Unlock()

	full, err := s.scanAndBuild(ctx, opts, canonRoots, canonRefRoots, canonMG, reg, isOnlineOnly)
	if err != nil {
		return nil, err
	}

	s.cache.mu.Lock()
	s.cache.lastSnapshot = full
	s.cache.lastRoots = canonRoots
	s.cache.lastMyGenomesRoot = canonMG
	s.cache.lastRegistryPath = opts.RegistryPath
	s.cache.lastRegistryStamp = regStamp
	s.cache.lastJobEpoch = snapOpts.JobEpoch
	s.cache.lastBuiltGen = curInvGen
	s.cache.mu.Unlock()

	return projectSnapshot(full, snapOpts), nil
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

func canonicalizeRoots(roots []string) []string {
	seen := make(map[string]struct{}, len(roots))
	out := make([]string, 0, len(roots))
	for _, raw := range roots {
		trimmed := strings.TrimSpace(raw)
		if trimmed == "" || IsNetworkPath(trimmed) {
			continue
		}
		canon, err := confined.CanonicalRoot(trimmed)
		if err != nil {
			continue
		}
		if _, dup := seen[canon]; dup {
			continue
		}
		seen[canon] = struct{}{}
		out = append(out, canon)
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

// validateCachedTree checks that every cached directory, config file, genomic file, and index
// sidecar in canonRoots still has the exact same kernel stat metadata without running ReadDir
// or opening any file content. Returns false on any detected change, error, or symlink swap.
func (s *Service) validateCachedTree(
	ctx context.Context,
	canonRoots []string,
	workers int,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) bool {
	s.cache.mu.Lock()
	dirsCopy := make(map[string]*cachedDirEntry, len(s.cache.dirs))
	for k, v := range s.cache.dirs {
		dirsCopy[k] = v
	}
	s.cache.mu.Unlock()

	var validateDir func(dirFD *os.File, dirPath string, allowParallel bool) bool
	validateDir = func(dirFD *os.File, dirPath string, allowParallel bool) bool {
		if ctx.Err() != nil {
			return false
		}
		entry, ok := dirsCopy[dirPath]
		if !ok {
			return false
		}
		if entry.HitEntryLimit {
			return false
		}
		dirMeta, err := confined.FileHandleMeta(dirFD)
		if err != nil || !dirMeta.IsDir {
			return false
		}
		curDirStamp := FileStamp{
			Dev:     dirMeta.Dev,
			Ino:     dirMeta.Ino,
			Size:    dirMeta.Size,
			MtimeNs: dirMeta.MtimeNs,
			CtimeNs: dirMeta.CtimeNs,
		}
		if !sameDirStamp(curDirStamp, entry.Stamp) {
			return false
		}
		if entry.IsRefFolder {
			return true
		}

		// Validate genome-config.toml if cached.
		if entry.HasCatalog {
			meta, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName)
			if err != nil || meta.IsSymlink || !meta.IsRegular {
				return false
			}
			st := stampFromMeta(meta)
			if st != entry.CatalogStamp {
				return false
			}
			online := meta.IsOnlineOnly
			if !online && (customOnlineHook || runtime.GOOS == "windows") {
				if o, oerr := isOnlineOnly(ctx, filepath.Join(dirPath, GenomeConfigFileName)); oerr != nil || o {
					online = true
				}
			}
			if online != entry.Catalog.OnlineOnly {
				return false
			}
		}

		// Validate wgsextract.sample.toml if cached.
		if entry.HasWorkspace {
			meta, err := confined.StatChildNoFollow(dirFD, WorkspaceFileName)
			if err != nil || meta.IsSymlink || !meta.IsRegular {
				return false
			}
			st := stampFromMeta(meta)
			if st != entry.WorkspaceStamp {
				return false
			}
			online := meta.IsOnlineOnly
			if !online && (customOnlineHook || runtime.GOOS == "windows") {
				if o, oerr := isOnlineOnly(ctx, filepath.Join(dirPath, WorkspaceFileName)); oerr != nil || o {
					online = true
				}
			}
			wsOnline := entry.Workspace != nil && entry.Workspace.OnlineOnly
			if online != wsOnline {
				return false
			}
		}

		// Validate tracked genomic files (catches in-place writes, symlink swaps, cloud eviction).
		for _, f := range entry.Files {
			meta, err := confined.StatChildNoFollow(dirFD, f.Name)
			if err != nil {
				return false
			}
			online := false
			if meta.IsSymlink {
				if runtime.GOOS == "windows" {
					if o, oerr := isOnlineOnly(ctx, f.Path); oerr == nil && o {
						online = true
					} else {
						return false
					}
				} else {
					return false
				}
			} else if !meta.IsRegular {
				return false
			} else {
				online = meta.IsOnlineOnly
				if !online && (customOnlineHook || runtime.GOOS == "windows") {
					if o, oerr := isOnlineOnly(ctx, f.Path); oerr != nil || o {
						online = true
					}
				}
			}
			if stampFromMeta(meta) != f.Stamp || online != f.OnlineOnly {
				return false
			}
		}

		// Validate tracked index sidecars (catches stale/updated .bai/.crai/.tbi/.csi).
		for idxName, idxStamp := range entry.IndexFiles {
			meta, err := confined.StatChildNoFollow(dirFD, idxName)
			if err != nil || meta.IsSymlink || !meta.IsRegular {
				return false
			}
			if stampFromMeta(meta) != idxStamp {
				return false
			}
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

			var wg sync.WaitGroup
			for i := 0; i < w; i++ {
				wg.Add(1)
				go func() {
					defer wg.Done()
					for sub := range subCh {
						if isFailed() || ctx.Err() != nil {
							return
						}
						childFD, err := confined.OpenChildDirNoFollow(dirFD, sub)
						if err != nil {
							markFail()
							return
						}
						ok := validateDir(childFD, filepath.Join(dirPath, sub), false)
						_ = childFD.Close()
						if !ok {
							markFail()
							return
						}
					}
				}()
			}
			wg.Wait()
			return !isFailed()
		}

		for _, sub := range entry.Subdirs {
			childFD, err := confined.OpenChildDirNoFollow(dirFD, sub)
			if err != nil {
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

	for _, root := range canonRoots {
		rootFD, err := confined.OpenDirNoFollow(root)
		if err != nil {
			return false
		}
		ok := validateDir(rootFD, root, true)
		_ = rootFD.Close()
		if !ok {
			return false
		}
	}
	return true
}

type scannedDirResult struct {
	entry     *cachedDirEntry
	workspace *SampleWorkspace
	root      string
}

func (s *Service) scanAndBuild(
	ctx context.Context,
	opts Options,
	canonRoots []string,
	canonRefRoots []string,
	canonMG string,
	reg *RegistryFile,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*Library, error) {
	seenDirs := make(map[string]struct{})
	var scannedDirs []scannedDirResult
	totalEntries := 0
	totalFiles := 0
	truncated := false

	type walkItem struct {
		path      string
		depth     int
		root      string
		inherited *SampleWorkspace
	}

	var walkDir func(dirFD *os.File, item walkItem)
	walkDir = func(dirFD *os.File, item walkItem) {
		if ctx.Err() != nil {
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
		for _, refRoot := range canonRefRoots {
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
			s.cache.mu.Lock()
			s.cache.dirs[item.path] = &cachedDirEntry{
				Path:        item.path,
				Root:        item.root,
				Stamp:       dirStamp,
				IsRefFolder: true,
			}
			s.cache.mu.Unlock()
			return
		}

		// Try reusing cachedDirEntry when directory mtime/ctime and tracked files are unchanged.
		var dirEntry *cachedDirEntry
		s.cache.mu.Lock()
		prev := s.cache.dirs[item.path]
		s.cache.mu.Unlock()

		if prev != nil && !prev.IsRefFolder && !prev.HitEntryLimit && sameDirStamp(prev.Stamp, dirStamp) &&
			s.validateSingleDir(ctx, dirFD, prev, opts.IsOnlineOnlyPath != nil, isOnlineOnly) {
			s.cache.mu.Lock()
			s.cache.stats.DirCacheHits++
			s.cache.mu.Unlock()
			dirEntry = prev
			totalEntries += dirEntry.EntryCount
			totalFiles += len(dirEntry.Files)
		} else {
			s.cache.mu.Lock()
			s.cache.stats.DirCacheMisses++
			s.cache.mu.Unlock()
			var dirTruncated bool
			dirEntry, dirTruncated = s.scanSingleDir(
				ctx, dirFD, item.path, item.root, dirStamp, canonMG, opts,
				&totalEntries, &totalFiles, isOnlineOnly,
			)
			if dirTruncated {
				truncated = true
			}
			s.cache.mu.Lock()
			s.cache.dirs[item.path] = dirEntry
			s.cache.mu.Unlock()
		}

		ws := dirEntry.Workspace
		if ws == nil {
			ws = item.inherited
		}

		// Compute lazy wgse-fp1 fingerprints ONLY for non-online files that the active workspace references.
		if ws != nil && ws.Valid {
			for i := range dirEntry.Files {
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
				if fp, ferr := ComputeFingerprint(dirFD, f.Name); ferr == nil && fp != "" {
					f.Fingerprint = fp
					s.cache.putFingerprint(f.Path, f.Stamp, fp)
				}
			}
		}

		scannedDirs = append(scannedDirs, scannedDirResult{
			entry:     dirEntry,
			workspace: ws,
			root:      item.root,
		})

		// Recurse into visible non-symlink subdirectories.
		for _, sub := range dirEntry.Subdirs {
			if ctx.Err() != nil {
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
			childFD, err := confined.OpenChildDirNoFollow(dirFD, sub)
			if err != nil {
				// Refused symlink/junction or disappeared dir: skip safely.
				continue
			}
			walkDir(childFD, walkItem{
				path:      filepath.Join(item.path, sub),
				depth:     item.depth + 1,
				root:      item.root,
				inherited: ws,
			})
			_ = childFD.Close()
		}
	}

	for _, root := range canonRoots {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		rootFD, err := confined.OpenDirNoFollow(root)
		if err != nil {
			continue
		}
		walkDir(rootFD, walkItem{
			path:  root,
			depth: 0,
			root:  root,
		})
		_ = rootFD.Close()
	}

	if err := ctx.Err(); err != nil {
		return nil, err
	}

	return assembleLibrary(scannedDirs, opts.RegistryPath, reg, truncated), nil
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
		if err != nil {
			return false
		}
		online := false
		if meta.IsSymlink {
			if runtime.GOOS == "windows" {
				if o, oerr := isOnlineOnly(ctx, f.Path); oerr == nil && o {
					online = true
				} else {
					return false
				}
			} else {
				return false
			}
		} else if !meta.IsRegular {
			return false
		} else {
			online = meta.IsOnlineOnly
			if !online && (customOnlineHook || runtime.GOOS == "windows") {
				if o, oerr := isOnlineOnly(ctx, f.Path); oerr != nil || o {
					online = true
				}
			}
		}
		if stampFromMeta(meta) != f.Stamp || online != f.OnlineOnly {
			return false
		}
	}
	for idxName, idxStamp := range entry.IndexFiles {
		meta, err := confined.StatChildNoFollow(dirFD, idxName)
		if err != nil || meta.IsSymlink || !meta.IsRegular || stampFromMeta(meta) != idxStamp {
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
	canonMG string,
	opts Options,
	totalEntries, totalFiles *int,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*cachedDirEntry, bool) {
	entry := &cachedDirEntry{
		Path:       dirPath,
		Root:       rootPath,
		Stamp:      dirStamp,
		IndexFiles: make(map[string]FileStamp),
	}

	rawEntries, err := dirFD.ReadDir(-1)
	if err != nil {
		return entry, false
	}
	sort.Slice(rawEntries, func(i, j int) bool {
		return rawEntries[i].Name() < rawEntries[j].Name()
	})

	hasGenomeConfig := false
	hasWorkspace := false
	var workItems []fileWorkItem
	dirTruncated := false
	parentName := filepath.Base(dirPath)

	for _, de := range rawEntries {
		if ctx.Err() != nil {
			break
		}
		name := de.Name()
		*totalEntries++
		entry.EntryCount++
		if *totalEntries > opts.MaxEntries || *totalFiles >= opts.MaxFiles {
			dirTruncated = true
			entry.HitEntryLimit = true
			break
		}

		if name == GenomeConfigFileName {
			hasGenomeConfig = true
			continue
		}
		if name == WorkspaceFileName {
			hasWorkspace = true
			continue
		}
		if !IsVisibleName(name) {
			continue
		}

		// Inspect entry strictly via handle-relative no-follow metadata lookup.
		meta, serr := confined.StatChildNoFollow(dirFD, name)
		if serr != nil {
			continue
		}

		if meta.IsDir && !meta.IsSymlink {
			entry.Subdirs = append(entry.Subdirs, name)
			continue
		}

		fullPath := filepath.Join(dirPath, name)
		onlineOnly := false
		if meta.IsSymlink {
			// Never follow symlinks/junctions. On Windows, check whether a non-dir reparse
			// point is actually a cloud-offline placeholder (which we NEVER open).
			if runtime.GOOS == "windows" && !meta.IsDir {
				if o, oerr := isOnlineOnly(ctx, fullPath); oerr == nil && o {
					onlineOnly = true
				} else {
					continue
				}
			} else {
				continue
			}
		} else if !meta.IsRegular {
			continue
		} else {
			onlineOnly = meta.IsOnlineOnly
			if !onlineOnly {
				if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
					onlineOnly = true
				}
			}
		}

		stamp := stampFromMeta(meta)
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

	// Read genome-config.toml and wgsextract.sample.toml strictly confined & cloud-safe.
	if hasGenomeConfig {
		catRes, catStamp := ReadGenomeConfigConfined(ctx, dirFD, dirPath, isOnlineOnly)
		if catStamp != nil {
			entry.HasCatalog = true
			entry.CatalogStamp = *catStamp
			entry.Catalog = catRes
		}
	}
	if hasWorkspace {
		inMG := canonMG != "" && dirPath != canonMG && isPathWithinRoot(dirPath, canonMG)
		ws, wsStamp := ReadSampleWorkspaceConfined(ctx, dirFD, dirPath, hasGenomeConfig, inMG, isOnlineOnly)
		if wsStamp != nil {
			entry.HasWorkspace = true
			entry.WorkspaceStamp = *wsStamp
			entry.Workspace = ws
		}
	}

	// Inspect genomic/microarray candidate files (reusing headerCache, concurrent for cold items).
	results := make([]inspectedFile, len(workItems))
	validMask := make([]bool, len(workItems))
	var toInspect []int

	for i, wi := range workItems {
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
				wi := workItems[idx]
				info, ierr := inspectChildFile(dirFD, parentName, wi.name, wi.meta, wi.suffixKind, wi.needsContent)
				if ierr != nil {
					continue
				}
				s.cache.putHeader(wi.path, wi.stamp, info)
				results[idx] = info
				validMask[idx] = info.Kind != "" && !info.HeaderOnlySkipped
			}
		} else {
			jobsCh := make(chan int, len(toInspect))
			for _, idx := range toInspect {
				jobsCh <- idx
			}
			close(jobsCh)

			var wg sync.WaitGroup
			for w := 0; w < workers; w++ {
				wg.Add(1)
				go func() {
					defer wg.Done()
					for idx := range jobsCh {
						if ctx.Err() != nil {
							return
						}
						wi := workItems[idx]
						info, ierr := inspectChildFile(dirFD, parentName, wi.name, wi.meta, wi.suffixKind, wi.needsContent)
						if ierr != nil {
							continue
						}
						s.cache.putHeader(wi.path, wi.stamp, info)
						results[idx] = info
						validMask[idx] = info.Kind != "" && !info.HeaderOnlySkipped
					}
				}()
			}
			wg.Wait()
		}
	}

	for i, wi := range workItems {
		if !validMask[i] {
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

	return entry, dirTruncated
}

func assembleLibrary(
	scannedDirs []scannedDirResult,
	registryPath string,
	reg *RegistryFile,
	truncated bool,
) *Library {
	// Collect all MyGenomesEntry overlays from scanned directories.
	var allOverlays []*MyGenomesEntry
	catalogByFolder := make(map[string]*MyGenomesEntry)
	unreadableByFolder := make(map[string]bool)
	catalogFileOwner := make(map[string]string) // pathKey(filePath) -> personID
	catalogFileHidden := make(map[string]bool)  // pathKey(filePath) -> hidden

	for _, sd := range scannedDirs {
		if sd.entry.HasCatalog {
			if sd.entry.Catalog.Unreadable {
				unreadableByFolder[sd.entry.Path] = true
			}
			if sd.entry.Catalog.Entry != nil {
				ov := sd.entry.Catalog.Entry
				allOverlays = append(allOverlays, ov)
				catalogByFolder[sd.entry.Path] = ov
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
	}

	peopleMap := make(map[string]*LibraryPerson)
	personOverlay := make(map[string]*MyGenomesEntry)
	personFolders := make(map[string][2]string) // personID -> [ownerPath, rootPath]
	var unassigned []LibraryFile
	var unlisted []LibraryFile
	stampsByID := make(map[string][5]int64)
	locationsByID := make(map[string]string)

	var regOrigins map[string]Origin
	if reg != nil {
		regOrigins = reg.Origins
	}

	ensurePerson := func(personID, defaultName, ownerPath, rootPath string) *LibraryPerson {
		if p, exists := peopleMap[personID]; exists {
			return p
		}
		ov := catalogByFolder[ownerPath]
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
			rel, err := filepath.Rel(rootPath, ownerPath)
			if err == nil && rel != "" && rel != "." {
				p.Folder = filepath.ToSlash(filepath.Join(filepath.Base(rootPath), rel))
			} else {
				p.Folder = filepath.Base(rootPath)
			}
			p.Location = ownerPath
			personFolders[personID] = [2]string{ownerPath, rootPath}
		}
		if unreadableByFolder[ownerPath] {
			p.CatalogUnreadable = true
		}
		peopleMap[personID] = p
		return p
	}

	// Ensure active My Genomes catalog entries appear even if their folder currently has 0 files.
	for _, sd := range scannedDirs {
		if !sd.entry.HasCatalog {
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

	// Find nearest enclosing catalog folder for a scanned directory (if any).
	findEnclosingCatalog := func(dirPath, rootPath string) (*MyGenomesEntry, string) {
		cur := dirPath
		for {
			if ov, ok := catalogByFolder[cur]; ok {
				return ov, cur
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
		return nil, ""
	}

	for _, sd := range scannedDirs {
		folder := sd.entry.Path
		root := sd.root
		ws := sd.workspace

		// Determine owner person for files in this directory.
		enclosingCat, catFolder := findEnclosingCatalog(folder, root)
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
			stampsByID[fileID] = f.Stamp.Tuple()
			locationsByID[fileID] = f.Path

			// Check if an active catalog explicitly claims this file.
			targetPersonID := ""
			targetOwner := owner
			targetOwnerName := ownerName
			isAssigned := assignOwner

			if claimedPID, ok := catalogFileOwner[pk]; ok {
				targetPersonID = claimedPID
				isAssigned = true
				if pair, exists := personFolders[claimedPID]; exists {
					targetOwner = pair[0]
				}
			} else if isAssigned {
				targetPersonID = PathID(targetOwner)
				// Check catalog exclusion for files inside a catalog folder.
				if enclosingCat != nil {
					if _, excl := enclosingCat.ExcludedPathKeys[pk]; excl {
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
				} else if ov := catalogByFolder[targetOwner]; ov != nil && ov.Removed {
					isAssigned = false
					targetPersonID = ""
				}
			}

			origin := EffectiveOrigin(fileID, f.Path, regOrigins, allOverlays)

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
				Location:   f.Path,
				Origin:     origin,
			}

			if isAssigned && targetOwner != "" && folder != targetOwner && isPathWithinRoot(folder, targetOwner) {
				if rel, err := filepath.Rel(targetOwner, folder); err == nil && rel != "." && rel != "" {
					lf.Folder = filepath.ToSlash(rel)
				}
			}

			// Apply SampleWorkspace facts (overrides + detected) before header fallback.
			if !f.OnlineOnly && ws != nil {
				fpVal := f.Fingerprint
				ws.ApplyFacts(&lf, f.Path, func() string { return fpVal })
			}

			// Apply header-sniffed facts & readiness for local (non-online-only) files.
			if !f.OnlineOnly {
				applyHeaderFactsAndReadiness(&lf, f, sd.entry.IndexFiles)
			}

			// Check visibility (unlisted vs listed).
			hidden := catalogFileHidden[pk]
			if reg != nil {
				if vis, ok := reg.Visibility[fileID]; ok && vis.Hidden {
					hidden = true
				}
			}
			if !hidden {
				lf.Generation = FileGeneration(fileID, f.Stamp)
			}

			if hidden {
				unlisted = append(unlisted, lf)
				continue
			}

			if !isAssigned || targetPersonID == "" {
				unassigned = append(unassigned, lf)
				continue
			}

			p := ensurePerson(targetPersonID, targetOwnerName, targetOwner, root)
			p.Files = append(p.Files, lf)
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
		relateCompanions(p.Files, locationsByID)
		SummarizePersonSex(p)
		people = append(people, *p)
	}
	SortPeople(people)

	if unassigned == nil {
		unassigned = []LibraryFile{}
	}
	SortFiles(unassigned)
	relateCompanions(unassigned, locationsByID)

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

	regRev := ""
	if reg != nil {
		regRev = reg.Revision
	}
	lib.Version = computeLibraryVersion(registryPath, regRev, lib, stampsByID)
	return lib
}

func applyHeaderFactsAndReadiness(lf *LibraryFile, f cachedFileEntry, siblingIndexes map[string]FileStamp) {
	info := f.Inspected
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

	var readiness LibraryReadiness
	hasReadiness := false

	if info.Indexable && !info.Unaligned {
		if idxState := evaluateIndexReadiness(f.Name, lf.Kind, f.Stamp.MtimeNs, siblingIndexes); idxState != "" {
			readiness.Index = idxState
			hasReadiness = true
		}
	}
	if !isGenerated && !info.Unaligned {
		if info.VariantProblem != "" {
			readiness.VariantProblem = info.VariantProblem
			lf.Status = StatusNeedsFix
			hasReadiness = true
		}
		if info.PlainVCF {
			readiness.PlainVCF = true
			hasReadiness = true
		}
	}
	if info.CoordinateSorted != nil && !info.Unaligned {
		v := *info.CoordinateSorted
		readiness.CoordinateSorted = &v
		hasReadiness = true
	}

	if hasReadiness {
		lf.Readiness = &readiness
	}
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
			for slot, fid := range edit.Primary {
				if fid == "" {
					delete(chosen, slot)
				} else if _, ok := byID[fid]; ok {
					chosen[slot] = fid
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

// relateCompanions links plain VCFs to compressed .vcf.gz/.vcf.bgz siblings (compressed_copy_id)
// and links paired R1/R2 FASTQ mates (companion_ids) within the same directory.
func relateCompanions(files []LibraryFile, locations map[string]string) {
	if len(files) < 2 {
		return
	}
	type dirKey struct {
		dir  string
		name string
	}
	byDirName := make(map[dirKey]int, len(files))
	for i, f := range files {
		loc := locations[f.ID]
		if loc == "" {
			continue
		}
		byDirName[dirKey{dir: filepath.Dir(loc), name: strings.ToLower(f.Name)}] = i
	}

	for i := range files {
		f := &files[i]
		loc := locations[f.ID]
		if loc == "" {
			continue
		}
		dir := filepath.Dir(loc)
		lower := strings.ToLower(f.Name)

		// Plain VCF -> compressed sibling (.vcf.gz / .vcf.bgz).
		if (f.Kind == KindVCF || f.Kind == KindGVCF) && strings.HasSuffix(lower, ".vcf") {
			for _, ext := range []string{".gz", ".bgz"} {
				if idx, ok := byDirName[dirKey{dir: dir, name: lower + ext}]; ok && idx != i {
					f.CompressedCopyID = files[idx].ID
					break
				}
			}
		}

		// Paired FASTQ mates (_R1/_R2, _1/_2).
		if f.Kind == KindFASTQ {
			if mateName, ok := fastqMateCandidate(lower); ok {
				if idx, exists := byDirName[dirKey{dir: dir, name: mateName}]; exists && idx != i {
					f.CompanionIDs = append(f.CompanionIDs, files[idx].ID)
				}
			}
		}
	}
}

func fastqMateCandidate(lowerName string) (string, bool) {
	pairs := [][2]string{
		{"_r1.", "_r2."},
		{"_r2.", "_r1."},
		{"_r1_", "_r2_"},
		{"_r2_", "_r1_"},
		{"_1.f", "_2.f"},
		{"_2.f", "_1.f"},
	}
	for _, p := range pairs {
		if strings.Contains(lowerName, p[0]) {
			return strings.Replace(lowerName, p[0], p[1], 1), true
		}
	}
	return "", false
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
		Dev:     m.Dev,
		Ino:     m.Ino,
		Size:    m.Size,
		MtimeNs: m.MtimeNs,
		CtimeNs: m.CtimeNs,
	}
}

func computeLibraryVersion(registryPath, registryRevision string, lib *Library, stamps map[string][5]int64) string {
	payload := struct {
		RegID  string              `json:"reg_id"`
		RegRev string              `json:"reg_rev"`
		Lib    *Library            `json:"lib"`
		Stamps map[string][5]int64 `json:"stamps"`
	}{
		RegID:  PathID(registryPath),
		RegRev: registryRevision,
		Lib:    lib,
		Stamps: stamps,
	}
	raw, _ := json.Marshal(payload)
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// ErrInvalidRoot indicates an invalid or unresolvable root directory.
var ErrInvalidRoot = errors.New("invalid library root")
