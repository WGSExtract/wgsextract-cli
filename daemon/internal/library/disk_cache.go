package library

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// DiskCacheFilename is the versioned SSD scan cache stored strictly inside the daemon's
	// local state directory (never inside library or NAS folders).
	DiskCacheFilename = "library-scan-cache.v1.json"
	// Version 3 discards VCF outcomes cached from interrupted or unverified probes.
	diskCacheSchemaVersion = 3
	warmScopeVersion       = 2
	maxDiskCacheBytes      = 16 << 20 // 16 MiB fail-open ceiling
	diskCacheFlushDebounce = 500 * time.Millisecond
)

type diskHeaderEntry struct {
	Path  string        `json:"path"`
	Stamp FileStamp     `json:"stamp"`
	Info  inspectedFile `json:"info"`
}

type diskFPEntry struct {
	Path        string    `json:"path"`
	Stamp       FileStamp `json:"stamp"`
	Fingerprint string    `json:"fp"`
}

type diskVCFOrderEntry struct {
	Path    string    `json:"path"`
	Stamp   FileStamp `json:"stamp"`
	Problem string    `json:"problem"`
}

type diskVCFCopyEntry struct {
	SourcePath  string    `json:"src_path"`
	SourceStamp FileStamp `json:"src_stamp"`
	CopyPath    string    `json:"copy_path"`
	CopyStamp   FileStamp `json:"copy_stamp"`
	Same        bool      `json:"same"`
}

// snapshotScopeFingerprint captures every configuration, scanner-limit, and registry/verdict
// input that affects a Library snapshot. Any warm record lacking a valid ScopeVersion or
// differing on any field is rejected as a warm cache miss.
type snapshotScopeFingerprint struct {
	AllowedRootsAccessOnly bool               `json:"allowed_roots_access_only"`
	WorkspaceDir           string             `json:"workspace_dir,omitempty"`
	ScopeVersion           int                `json:"scope_version"`
	Roots                  []string           `json:"roots"`
	BrowseRoots            []string           `json:"browse_roots"`
	ReferenceRoots         []string           `json:"reference_roots,omitempty"`
	MyGenomesRoot          string             `json:"mygenomes_root,omitempty"`
	RegistryPath           string             `json:"registry_path,omitempty"`
	RegistryStatus         RegistryReadStatus `json:"registry_status"`
	RegistryStamp          *FileStamp         `json:"registry_stamp,omitempty"`
	RegistryRevision       string             `json:"registry_revision,omitempty"`
	VerdictsStamp          *FileStamp         `json:"verdicts_stamp,omitempty"`
	MaxDepth               int                `json:"max_depth"`
	MaxEntries             int                `json:"max_entries"`
	MaxFiles               int                `json:"max_files"`
}

func (f snapshotScopeFingerprint) clone() snapshotScopeFingerprint {
	cp := f
	cp.Roots = append([]string(nil), f.Roots...)
	cp.BrowseRoots = append([]string(nil), f.BrowseRoots...)
	cp.ReferenceRoots = append([]string(nil), f.ReferenceRoots...)
	if f.RegistryStamp != nil {
		st := *f.RegistryStamp
		cp.RegistryStamp = &st
	}
	if f.VerdictsStamp != nil {
		st := *f.VerdictsStamp
		cp.VerdictsStamp = &st
	}
	return cp
}

func sameSnapshotScope(a, b snapshotScopeFingerprint) bool {
	if a.ScopeVersion != warmScopeVersion || b.ScopeVersion != warmScopeVersion {
		return false
	}
	return sameStringSlice(a.Roots, b.Roots) &&
		sameStringSlice(a.BrowseRoots, b.BrowseRoots) &&
		sameStringSlice(a.ReferenceRoots, b.ReferenceRoots) &&
		a.MyGenomesRoot == b.MyGenomesRoot &&
		a.AllowedRootsAccessOnly == b.AllowedRootsAccessOnly &&
		a.WorkspaceDir == b.WorkspaceDir &&
		a.RegistryPath == b.RegistryPath &&
		a.RegistryStatus == b.RegistryStatus &&
		sameOptionalStamp(a.RegistryStamp, b.RegistryStamp) &&
		a.RegistryRevision == b.RegistryRevision &&
		sameOptionalStamp(a.VerdictsStamp, b.VerdictsStamp) &&
		a.MaxDepth == b.MaxDepth &&
		a.MaxEntries == b.MaxEntries &&
		a.MaxFiles == b.MaxFiles
}

type diskSnapshot struct {
	Library               *Library                 `json:"library"`
	Scope                 snapshotScopeFingerprint `json:"scope"`
	HasDesktopSelections  bool                     `json:"has_desktop_selections,omitempty"`
	Enrichment            scanEnrichmentMask       `json:"enrichment,omitempty"`
	WithheldRemoteFileIDs []string                 `json:"withheld_remote_file_ids,omitempty"`
}

type diskScanCachePayload struct {
	Version      int                 `json:"version"`
	Headers      []diskHeaderEntry   `json:"headers,omitempty"`
	Fingerprints []diskFPEntry       `json:"fingerprints,omitempty"`
	BrowseFPs    []diskFPEntry       `json:"browse_fps,omitempty"`
	VCFOrders    []diskVCFOrderEntry `json:"vcf_orders,omitempty"`
	VCFCopies    []diskVCFCopyEntry  `json:"vcf_copies,omitempty"`
	LastSnapshot *diskSnapshot       `json:"last_snapshot,omitempty"`
}

func hasDotDotSegment(p string) bool {
	for _, seg := range strings.FieldsFunc(p, func(r rune) bool { return r == '/' || r == '\\' }) {
		if seg == ".." {
			return true
		}
	}
	return false
}

// cacheDirConfig distinguishes disabled/overlapping caches (ok=false) from
// unverifiable containment (err!=nil), which must retain pending writes for retry.
func (s *Service) cacheDirConfig() (string, []string, bool, error) {
	s.cfgMu.RLock()
	cacheDir := strings.TrimSpace(s.opts.CacheDir)
	roots := append([]string(nil), s.opts.AllowedRoots...)
	browseRoots := append([]string(nil), s.opts.BrowseRoots...)
	refRoots := append([]string(nil), s.opts.ReferenceRoots...)
	mgRoot := s.opts.MyGenomesRoot
	s.cfgMu.RUnlock()
	if cacheDir == "" || hasDotDotSegment(cacheDir) || hasDotDotSegment(mgRoot) {
		return "", nil, false, nil
	}
	for _, list := range [][]string{roots, browseRoots, refRoots} {
		for _, raw := range list {
			if hasDotDotSegment(raw) {
				return "", nil, false, nil
			}
		}
	}
	normRoots := normalizeConfiguredRoots(roots)
	normMG := normalizeConfiguredPath(mgRoot)
	scanRoots := effectiveScanRoots(normRoots, normMG)
	normBrowse := normalizeConfiguredRoots(browseRoots)
	normRef := normalizeConfiguredRoots(refRoots)

	protected := make([]string, 0, len(scanRoots)+len(normBrowse)+len(normRef))
	protected = append(protected, scanRoots...)
	protected = append(protected, normBrowse...)
	protected = append(protected, normRef...)

	probePath := filepath.Join(cacheDir, DiskCacheFilename)
	overlap, err := stateDirOverlap(probePath, protected)
	if err != nil {
		return "", nil, false, s.unverifiableOverlap()
	}
	if overlap {
		return "", nil, false, nil
	}
	// Also check canonicalized missing-root projections (deepest existing ancestor resolved
	// via EvalSymlinks + remaining non-existent suffix) against the cache directory.
	canonCache := mapDarwinSystemRootAlias(filepath.Clean(cacheDir))
	if absCache, err := filepath.Abs(canonCache); err == nil {
		canonCache = mapDarwinSystemRootAlias(filepath.Clean(absCache))
	}
	specs := resolveProtectedRootSpecs(protected)
	if protectedRootsUncertain(specs) {
		return "", nil, false, s.unverifiableOverlap()
	}
	for _, spec := range specs {
		if spec.canonicalPath != "" && isPathWithinRoot(canonCache, spec.canonicalPath) {
			return "", nil, false, nil
		}
	}
	return cacheDir, protected, true, nil
}

// protectedRootSpec captures both existing protected roots (verified by file identity) and
// initially non-existent protected roots (including dangling symlinks resolved through their
// target projection), failing closed via uncertain when containment cannot be established.
type protectedRootSpec struct {
	existing        *confined.FileMeta
	ancestor        *confined.FileMeta
	pendingSegments []string
	canonicalPath   string
	uncertain       bool
}

// expandSymlinksIncludingDangling walks path components from the volume root using os.Lstat
// and os.Readlink so both existing and dangling symlinks (e.g., alias -> real/future where
// real/future does not exist yet) project onto their real target path. Returns ok=false on
// symlink loops, unreadable symlink targets, or unexpected stat errors so callers fail closed.
func expandSymlinksIncludingDangling(cleanAbs string) (string, bool) {
	const maxSymlinkHops = 40
	cur := mapDarwinSystemRootAlias(filepath.Clean(cleanAbs))
	hops := 0
	for {
		vol := filepath.VolumeName(cur)
		volRoot := vol + string(os.PathSeparator)
		rest := strings.TrimPrefix(cur, volRoot)
		if rest == "" {
			return cur, true
		}
		segs := strings.Split(filepath.ToSlash(rest), "/")
		prefix := volRoot
		expanded := false
		for i, seg := range segs {
			if seg == "" || seg == "." {
				continue
			}
			next := filepath.Join(prefix, seg)
			lfi, err := os.Lstat(next)
			if err != nil {
				if errors.Is(err, os.ErrNotExist) {
					return filepath.Clean(filepath.Join(append([]string{prefix}, segs[i:]...)...)), true
				}
				return "", false
			}
			if lfi.Mode()&os.ModeSymlink != 0 {
				hops++
				if hops > maxSymlinkHops {
					return "", false
				}
				target, rerr := os.Readlink(next)
				if rerr != nil {
					return "", false
				}
				// Leading parents in a relative target walk the already symlink-free
				// prefix. Parents after a name could cross an unresolved symlink.
				namedSegment := filepath.IsAbs(target)
				for _, part := range strings.FieldsFunc(target, func(r rune) bool { return r == '/' || r == '\\' }) {
					if part == ".." {
						if namedSegment {
							return "", false
						}
					} else if part != "." {
						namedSegment = true
					}
				}
				if !filepath.IsAbs(target) {
					target = filepath.Join(prefix, target)
				}
				rem := segs[i+1:]
				if len(rem) > 0 {
					target = filepath.Join(append([]string{target}, rem...)...)
				}
				cur = mapDarwinSystemRootAlias(filepath.Clean(target))
				expanded = true
				break
			}
			prefix = next
		}
		if !expanded {
			return prefix, true
		}
	}
}

func resolveProtectedRootSpecs(protectedRoots []string) []protectedRootSpec {
	if len(protectedRoots) == 0 {
		return nil
	}
	specs := make([]protectedRootSpec, 0, len(protectedRoots))
	err := dataless.WithoutMaterialization(func() error {
		for _, raw := range protectedRoots {
			if strings.TrimSpace(raw) == "" {
				continue
			}
			if hasDotDotSegment(raw) {
				specs = append(specs, protectedRootSpec{uncertain: true})
				continue
			}
			absR, err := filepath.Abs(raw)
			if err != nil {
				specs = append(specs, protectedRootSpec{uncertain: true})
				continue
			}
			cleanR := mapDarwinSystemRootAlias(filepath.Clean(absR))
			expandedR, err := resolveOverlapPath(cleanR)
			if err != nil {
				specs = append(specs, protectedRootSpec{uncertain: true})
				continue
			}
			var revPending []string
			cur := expandedR
			var found *confined.FileMeta
			var statErr error
			for {
				if _, serr := os.Stat(cur); serr == nil {
					var meta confined.FileMeta
					if meta, statErr = confined.StatPath(cur, true); statErr == nil {
						found = &meta
					}
					break
				} else if !errors.Is(serr, os.ErrNotExist) {
					statErr = serr
					break
				}
				parent := filepath.Dir(cur)
				if parent == cur {
					break
				}
				revPending = append(revPending, filepath.Base(cur))
				cur = parent
			}
			if statErr != nil {
				specs = append(specs, protectedRootSpec{uncertain: true})
				continue
			}
			if found == nil {
				specs = append(specs, protectedRootSpec{canonicalPath: expandedR})
				continue
			}
			canonCur := cur
			if resolved, rerr := filepath.EvalSymlinks(cur); rerr == nil {
				canonCur = mapDarwinSystemRootAlias(filepath.Clean(resolved))
			} else {
				specs = append(specs, protectedRootSpec{uncertain: true})
				continue
			}
			if len(revPending) == 0 {
				specs = append(specs, protectedRootSpec{
					existing:      found,
					canonicalPath: canonCur,
				})
				continue
			}
			pending := make([]string, len(revPending))
			for i := range revPending {
				pending[i] = revPending[len(revPending)-1-i]
			}
			canonParts := append([]string{canonCur}, pending...)
			specs = append(specs, protectedRootSpec{
				ancestor:        found,
				pendingSegments: pending,
				canonicalPath:   filepath.Clean(filepath.Join(canonParts...)),
			})
		}
		return nil
	})
	if err != nil {
		return []protectedRootSpec{{uncertain: true}}
	}
	return specs
}

func protectedRootsUncertain(specs []protectedRootSpec) bool {
	for _, spec := range specs {
		if spec.uncertain {
			return true
		}
	}
	return false
}

func handleMatchesAnySpec(dirFD *os.File, curPath string, specs []protectedRootSpec) bool {
	if len(specs) == 0 {
		return false
	}
	meta, err := confined.FileHandleMeta(dirFD)
	if err != nil {
		// Fail closed if handle identity cannot be verified.
		return true
	}
	cleanCur := filepath.Clean(curPath)
	for _, spec := range specs {
		if spec.uncertain {
			return true
		}
		if spec.existing != nil && meta.MayBeSameObject(*spec.existing) {
			return true
		}
		if spec.canonicalPath != "" && isPathWithinRoot(cleanCur, spec.canonicalPath) {
			return true
		}
	}
	return false
}

// prospectiveChildBlocked reports whether opening or creating childSeg under parentFD
// (at canonical path parentPath) would equal or enter any existing or not-yet-existing
// protected root. Checked strictly BEFORE every MkdirChildNoFollow.
func prospectiveChildBlocked(parentFD *os.File, parentPath, childSeg string, specs []protectedRootSpec) bool {
	if len(specs) == 0 {
		return false
	}
	parentMeta, err := confined.FileHandleMeta(parentFD)
	if err != nil {
		return true
	}
	prospective := filepath.Clean(filepath.Join(parentPath, childSeg))
	for _, spec := range specs {
		if spec.uncertain {
			return true
		}
		if spec.existing != nil && parentMeta.MayBeSameObject(*spec.existing) {
			return true
		}
		if spec.canonicalPath != "" && isPathWithinRoot(prospective, spec.canonicalPath) {
			return true
		}
		if spec.ancestor != nil && len(spec.pendingSegments) == 1 &&
			parentMeta.MayBeSameObject(*spec.ancestor) &&
			PathKey(childSeg) == PathKey(spec.pendingSegments[0]) {
			return true
		}
	}
	return false
}

// mapDarwinSystemRootAlias rewrites ONLY Apple SIP root-level system symlinks
// (/var -> private/var, /tmp -> private/tmp) when verified on darwin via os.Readlink
// so macOS system temp dirs work while every user/non-SIP symlink anywhere in the path
// is strictly refused by OpenChildDirNoFollow.
func mapDarwinSystemRootAlias(cleanDir string) string {
	if runtime.GOOS != "darwin" {
		return cleanDir
	}
	for _, pair := range [][2]string{
		{"/var", "private/var"},
		{"/tmp", "private/tmp"},
	} {
		prefix, wantTarget := pair[0], pair[1]
		if cleanDir != prefix && !strings.HasPrefix(cleanDir, prefix+"/") {
			continue
		}
		if target, err := os.Readlink(prefix); err == nil && (target == wantTarget || target == "/"+wantTarget) {
			return "/private" + cleanDir
		}
	}
	return cleanDir
}

// openSafeCacheDir opens (and when create is true, creates) cacheDir strictly component-by-component
// from the OS volume root using confined no-follow directory handles, refusing every symlink ancestor
// or symlink leaf and verifying protected-root identity (for both existing and initially missing
// protected roots) at EVERY directory step BEFORE any MkdirChildNoFollow and on the final handle.
func openSafeCacheDir(cacheDir string, protectedRoots []string, create bool) (*os.File, error) {
	trimmed := strings.TrimSpace(cacheDir)
	if trimmed == "" || strings.ContainsRune(trimmed, 0) {
		return nil, os.ErrNotExist
	}
	absDir, err := filepath.Abs(trimmed)
	if err != nil {
		return nil, err
	}
	cleanDir := mapDarwinSystemRootAlias(filepath.Clean(absDir))

	vol := filepath.VolumeName(cleanDir)
	volRoot := vol + string(filepath.Separator)
	rest := strings.TrimPrefix(cleanDir, volRoot)
	if rest == cleanDir {
		return nil, confined.ErrOutsideRoot
	}

	specs := resolveProtectedRootSpecs(protectedRoots)
	if protectedRootsUncertain(specs) {
		return nil, errUnverifiableOverlap
	}

	cur, err := confined.OpenDirNoFollow(volRoot)
	if err != nil {
		return nil, err
	}
	curPath := volRoot
	if handleMatchesAnySpec(cur, curPath, specs) {
		_ = cur.Close()
		return nil, confined.ErrOutsideRoot
	}

	if rest != "" {
		for _, seg := range strings.Split(filepath.ToSlash(rest), "/") {
			if seg == "" {
				continue
			}
			if seg == "." || seg == ".." || strings.ContainsRune(seg, 0) {
				_ = cur.Close()
				return nil, confined.ErrOutsideRoot
			}
			// Re-verify parent handle and prospective child against existing AND missing
			// protected roots strictly BEFORE opening or creating any child directory.
			if handleMatchesAnySpec(cur, curPath, specs) || prospectiveChildBlocked(cur, curPath, seg, specs) {
				_ = cur.Close()
				return nil, confined.ErrOutsideRoot
			}
			next, oerr := confined.OpenChildDirNoFollow(cur, seg)
			if oerr != nil && errors.Is(oerr, os.ErrNotExist) && create {
				if merr := confined.MkdirChildNoFollow(cur, seg, 0o700); merr != nil && !errors.Is(merr, os.ErrExist) {
					_ = cur.Close()
					return nil, merr
				}
				next, oerr = confined.OpenChildDirNoFollow(cur, seg)
			}
			_ = cur.Close()
			if oerr != nil {
				return nil, oerr
			}
			cur = next
			curPath = filepath.Join(curPath, seg)
			if handleMatchesAnySpec(cur, curPath, specs) {
				_ = cur.Close()
				return nil, confined.ErrOutsideRoot
			}
		}
	}

	meta, err := confined.FileHandleMeta(cur)
	if err != nil || !meta.IsDir || meta.IsSymlink || meta.IsOnlineOnly {
		_ = cur.Close()
		if err != nil {
			return nil, err
		}
		if meta.IsSymlink {
			return nil, confined.ErrSymlink
		}
		if meta.IsOnlineOnly {
			return nil, confined.ErrOnlineOnly
		}
		return nil, os.ErrInvalid
	}
	if handleMatchesAnySpec(cur, curPath, specs) {
		_ = cur.Close()
		return nil, confined.ErrOutsideRoot
	}
	return cur, nil
}

func (s *Service) loadDiskCache(cacheDir string, protectedRoots []string) *diskScanCachePayload {
	dirFD, err := openSafeCacheDir(cacheDir, protectedRoots, false)
	if err != nil {
		if errors.Is(err, errUnverifiableOverlap) {
			_ = s.unverifiableOverlap()
		}
		return nil
	}
	defer dirFD.Close()

	meta, err := confined.StatChildNoFollow(dirFD, DiskCacheFilename)
	if err != nil || meta.IsSymlink || !meta.IsRegular || meta.IsOnlineOnly || meta.Size <= 0 || meta.Size > maxDiskCacheBytes {
		return nil
	}

	f, err := confined.OpenChildFileNoFollow(dirFD, DiskCacheFilename, false)
	if err != nil {
		return nil
	}
	defer f.Close()

	fmeta, err := confined.FileHandleMeta(f)
	if err != nil || !fmeta.IsRegular || fmeta.IsSymlink || fmeta.IsOnlineOnly || fmeta.Size <= 0 || fmeta.Size > maxDiskCacheBytes {
		return nil
	}

	data, err := io.ReadAll(io.LimitReader(f, maxDiskCacheBytes+1))
	if err != nil || len(data) == 0 || len(data) > maxDiskCacheBytes {
		return nil
	}

	var payload diskScanCachePayload
	if err := json.Unmarshal(data, &payload); err != nil {
		return nil
	}
	if payload.Version != diskCacheSchemaVersion {
		return nil
	}
	return &payload
}

func collectWithheldRemoteIDs(lib *Library) []string {
	if lib == nil {
		return nil
	}
	seen := make(map[string]struct{})
	var ids []string
	visit := func(files []LibraryFile) {
		for _, f := range files {
			if f.withholdRemote && f.ID != "" {
				if _, dup := seen[f.ID]; !dup {
					seen[f.ID] = struct{}{}
					ids = append(ids, f.ID)
				}
			}
		}
	}
	for _, p := range lib.People {
		visit(p.Files)
	}
	visit(lib.Unassigned)
	visit(lib.Unlisted)
	return ids
}

func restoreInternalFileFlags(lib *Library, withheldIDs []string) {
	if lib == nil {
		return
	}
	withheld := make(map[string]struct{}, len(withheldIDs))
	for _, id := range withheldIDs {
		if id != "" {
			withheld[id] = struct{}{}
		}
	}
	fix := func(files []LibraryFile) {
		for i := range files {
			files[i].OnlineOnly = files[i].Status == StatusOnlineOnly
			if _, ok := withheld[files[i].ID]; ok {
				files[i].withholdRemote = true
			}
		}
	}
	for i := range lib.People {
		fix(lib.People[i].Files)
	}
	fix(lib.Unassigned)
	fix(lib.Unlisted)
}

func (s *Service) applyDiskCachePayload(payload *diskScanCachePayload) {
	if payload == nil {
		return
	}
	s.cache.mu.Lock()
	defer s.cache.mu.Unlock()

	for i, e := range payload.Headers {
		if i >= maxHeaderCacheEntries {
			break
		}
		if e.Path == "" {
			continue
		}
		s.cache.headers[headerCacheKey{Path: e.Path, Stamp: e.Stamp}] = e.Info
	}
	for i, e := range payload.Fingerprints {
		if i >= maxFPCacheEntries {
			break
		}
		if e.Path == "" || e.Fingerprint == "" {
			continue
		}
		s.cache.fingerprints[headerCacheKey{Path: e.Path, Stamp: e.Stamp}] = e.Fingerprint
	}
	for i, e := range payload.BrowseFPs {
		if i >= maxBrowseFPCacheEntries {
			break
		}
		if e.Path == "" || e.Fingerprint == "" {
			continue
		}
		s.cache.browseFPs[headerCacheKey{Path: e.Path, Stamp: e.Stamp}] = e.Fingerprint
	}
	for i, e := range payload.VCFOrders {
		if i >= maxVCFCopyCacheEntries {
			break
		}
		if e.Path == "" {
			continue
		}
		s.cache.vcfOrders[headerCacheKey{Path: e.Path, Stamp: e.Stamp}] = e.Problem
	}
	for i, e := range payload.VCFCopies {
		if i >= maxVCFCopyCacheEntries {
			break
		}
		if e.SourcePath == "" || e.CopyPath == "" {
			continue
		}
		s.cache.vcfCopies[vcfCopyCacheKey{
			SourcePath:  e.SourcePath,
			SourceStamp: e.SourceStamp,
			CopyPath:    e.CopyPath,
			CopyStamp:   e.CopyStamp,
		}] = e.Same
	}
	// Reject warm snapshots lacking a valid versioned scope fingerprint.
	if payload.LastSnapshot != nil && payload.LastSnapshot.Library != nil && payload.LastSnapshot.Scope.ScopeVersion == warmScopeVersion {
		snap := payload.LastSnapshot.Library.Clone()
		restoreInternalFileFlags(snap, payload.LastSnapshot.WithheldRemoteFileIDs)
		s.cache.warmSnapshot = snap
		s.cache.warmScope = payload.LastSnapshot.Scope.clone()
		s.cache.warmHasDesktopSelections = payload.LastSnapshot.HasDesktopSelections
		s.cache.warmEnrichment = payload.LastSnapshot.Enrichment & enrichmentMaskAll
	}
}

func (s *Service) buildDiskCachePayload() (*diskScanCachePayload, uint64) {
	s.cache.mu.Lock()
	defer s.cache.mu.Unlock()

	seq := s.cache.dirtySeq

	payload := &diskScanCachePayload{
		Version: diskCacheSchemaVersion,
	}

	if len(s.cache.headers) > 0 {
		limit := len(s.cache.headers)
		if limit > maxHeaderCacheEntries {
			limit = maxHeaderCacheEntries
		}
		payload.Headers = make([]diskHeaderEntry, 0, limit)
		for k, info := range s.cache.headers {
			if len(payload.Headers) >= maxHeaderCacheEntries {
				break
			}
			payload.Headers = append(payload.Headers, diskHeaderEntry{
				Path:  k.Path,
				Stamp: k.Stamp,
				Info:  info,
			})
		}
	}
	if len(s.cache.fingerprints) > 0 {
		limit := len(s.cache.fingerprints)
		if limit > maxFPCacheEntries {
			limit = maxFPCacheEntries
		}
		payload.Fingerprints = make([]diskFPEntry, 0, limit)
		for k, fp := range s.cache.fingerprints {
			if len(payload.Fingerprints) >= maxFPCacheEntries {
				break
			}
			payload.Fingerprints = append(payload.Fingerprints, diskFPEntry{
				Path:        k.Path,
				Stamp:       k.Stamp,
				Fingerprint: fp,
			})
		}
	}
	if len(s.cache.browseFPs) > 0 {
		limit := len(s.cache.browseFPs)
		if limit > maxBrowseFPCacheEntries {
			limit = maxBrowseFPCacheEntries
		}
		payload.BrowseFPs = make([]diskFPEntry, 0, limit)
		for k, fp := range s.cache.browseFPs {
			if len(payload.BrowseFPs) >= maxBrowseFPCacheEntries {
				break
			}
			payload.BrowseFPs = append(payload.BrowseFPs, diskFPEntry{
				Path:        k.Path,
				Stamp:       k.Stamp,
				Fingerprint: fp,
			})
		}
	}
	if len(s.cache.vcfOrders) > 0 {
		limit := len(s.cache.vcfOrders)
		if limit > maxVCFCopyCacheEntries {
			limit = maxVCFCopyCacheEntries
		}
		payload.VCFOrders = make([]diskVCFOrderEntry, 0, limit)
		for k, problem := range s.cache.vcfOrders {
			if len(payload.VCFOrders) >= maxVCFCopyCacheEntries {
				break
			}
			payload.VCFOrders = append(payload.VCFOrders, diskVCFOrderEntry{
				Path:    k.Path,
				Stamp:   k.Stamp,
				Problem: problem,
			})
		}
	}
	if len(s.cache.vcfCopies) > 0 {
		limit := len(s.cache.vcfCopies)
		if limit > maxVCFCopyCacheEntries {
			limit = maxVCFCopyCacheEntries
		}
		payload.VCFCopies = make([]diskVCFCopyEntry, 0, limit)
		for k, same := range s.cache.vcfCopies {
			if len(payload.VCFCopies) >= maxVCFCopyCacheEntries {
				break
			}
			payload.VCFCopies = append(payload.VCFCopies, diskVCFCopyEntry{
				SourcePath:  k.SourcePath,
				SourceStamp: k.SourceStamp,
				CopyPath:    k.CopyPath,
				CopyStamp:   k.CopyStamp,
				Same:        same,
			})
		}
	}

	switch {
	case s.cache.lastDesktopSnapshot != nil && s.cache.lastScope.ScopeVersion == warmScopeVersion:
		snap := s.cache.lastDesktopSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Scope:                 s.cache.lastScope.clone(),
			HasDesktopSelections:  true,
			Enrichment:            s.cache.lastEnrichment,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	case s.cache.lastSnapshot != nil && s.cache.lastScope.ScopeVersion == warmScopeVersion:
		snap := s.cache.lastSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Scope:                 s.cache.lastScope.clone(),
			HasDesktopSelections:  false,
			Enrichment:            s.cache.lastEnrichment,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	case s.cache.warmSnapshot != nil && s.cache.warmScope.ScopeVersion == warmScopeVersion:
		snap := s.cache.warmSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Scope:                 s.cache.warmScope.clone(),
			HasDesktopSelections:  s.cache.warmHasDesktopSelections,
			Enrichment:            s.cache.warmEnrichment,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	}

	if s.cache.published != nil && s.cache.published.checksIncomplete {
		payload.LastSnapshot = nil
	}
	return payload, seq
}

func marshalBoundedDiskCache(payload *diskScanCachePayload) ([]byte, bool) {
	data, err := json.Marshal(payload)
	if err != nil {
		return nil, false
	}
	if len(data) <= maxDiskCacheBytes {
		return data, true
	}
	// Trim largest optional structures so the persisted cache strictly stays under maxDiskCacheBytes.
	trimmed := *payload
	trimmed.LastSnapshot = nil
	data, err = json.Marshal(&trimmed)
	if err != nil {
		return nil, false
	}
	for len(data) > maxDiskCacheBytes {
		reduced := false
		if len(trimmed.Headers) > 0 {
			trimmed.Headers = trimmed.Headers[:len(trimmed.Headers)/2]
			reduced = true
		}
		if len(trimmed.BrowseFPs) > 1 {
			trimmed.BrowseFPs = trimmed.BrowseFPs[:len(trimmed.BrowseFPs)/2]
			reduced = true
		}
		if len(trimmed.Fingerprints) > 1 {
			trimmed.Fingerprints = trimmed.Fingerprints[:len(trimmed.Fingerprints)/2]
			reduced = true
		}
		if !reduced {
			return nil, false
		}
		data, err = json.Marshal(&trimmed)
		if err != nil {
			return nil, false
		}
	}
	return data, true
}

func (s *Service) scheduleDiskFlush() {
	s.flushTimerMu.Lock()
	defer s.flushTimerMu.Unlock()
	if s.flushClosed {
		return
	}
	if s.flushTimer != nil {
		s.flushTimer.Reset(diskCacheFlushDebounce)
		return
	}
	s.flushTimer = time.AfterFunc(diskCacheFlushDebounce, func() {
		s.flushTimerMu.Lock()
		if s.flushClosed {
			s.flushTimerMu.Unlock()
			return
		}
		s.flushWG.Add(1)
		s.flushTimerMu.Unlock()
		defer s.flushWG.Done()
		_ = s.flushDiskCacheSync()
	})
}

func (s *Service) flushDiskCacheSync() error {
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()
	return s.flushDiskCacheLocked(false)
}

// flushDiskCacheLocked writes the scan cache while s.diskWriteMu is held, serializing
// admission, per-step protected-root identity checks, and atomic rename against root/option
// changes. dirty is cleared ONLY AFTER atomic rename succeeds.
func (s *Service) flushDiskCacheLocked(forceIfExists bool) error {
	cacheDir, protected, ok, configErr := s.cacheDirConfig()
	if configErr != nil {
		return configErr
	}
	if !ok {
		s.cache.mu.Lock()
		s.cache.dirty = false
		s.cache.mu.Unlock()
		return nil
	}
	dirty := s.cache.isDirty()
	if !dirty && !forceIfExists {
		return nil
	}

	dirFD, err := openSafeCacheDir(cacheDir, protected, dirty)
	if err != nil {
		if errors.Is(err, errUnverifiableOverlap) {
			return s.unverifiableOverlap()
		}
		if !dirty && errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	defer dirFD.Close()

	// Refuse symlink or non-regular targets fail-closed before atomic rename.
	if meta, serr := confined.StatChildNoFollow(dirFD, DiskCacheFilename); serr == nil {
		if meta.IsSymlink {
			return confined.ErrSymlink
		}
		if !meta.IsRegular {
			return confined.ErrNotRegular
		}
	} else if errors.Is(serr, os.ErrNotExist) {
		if !dirty {
			return nil
		}
	} else {
		return serr
	}

	// Re-verify protected-root identity on the opened handle before writing.
	latestCacheDir, latestProtected, stillOK, configErr := s.cacheDirConfig()
	if configErr != nil {
		return configErr
	}
	latestSpecs := resolveProtectedRootSpecs(latestProtected)
	if protectedRootsUncertain(latestSpecs) {
		return s.unverifiableOverlap()
	}
	if !stillOK || handleMatchesAnySpec(dirFD, latestCacheDir, latestSpecs) {
		s.cache.mu.Lock()
		s.cache.dirty = false
		s.cache.mu.Unlock()
		return nil
	}

	payload, seq := s.buildDiskCachePayload()
	data, fits := marshalBoundedDiskCache(payload)
	if !fits {
		return errors.New("library disk cache exceeds size limit")
	}

	if err := confined.WriteFileAtomicInDir(dirFD, DiskCacheFilename, data, 0o600); err != nil {
		// Keep dirty=true so a subsequent flush retries once the I/O issue resolves.
		return err
	}

	s.cache.mu.Lock()
	if s.cache.dirtySeq == seq {
		s.cache.dirty = false
	}
	s.cache.mu.Unlock()
	return nil
}

// unlinkStaleDiskCacheLocked removes an existing non-symlink cache file inside the verified
// cache directory when atomic rewrite fails during invalidation so a stale last_snapshot
// cannot be silently served after restart.
func (s *Service) unlinkStaleDiskCacheLocked() error {
	cacheDir, protected, ok, configErr := s.cacheDirConfig()
	if configErr != nil {
		return configErr
	}
	if !ok {
		return nil
	}
	dirFD, err := openSafeCacheDir(cacheDir, protected, false)
	if err != nil {
		if errors.Is(err, errUnverifiableOverlap) {
			return s.unverifiableOverlap()
		}
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		return err
	}
	defer dirFD.Close()
	if meta, serr := confined.StatChildNoFollow(dirFD, DiskCacheFilename); serr == nil {
		if meta.IsSymlink || !meta.IsRegular {
			return confined.ErrSymlink
		}
		return confined.UnlinkChildNoFollow(dirFD, DiskCacheFilename)
	} else if errors.Is(serr, os.ErrNotExist) {
		return nil
	} else {
		return serr
	}
}

// invalidateCacheDurable clears in-memory snapshots/directories and synchronously drops any
// persisted last_snapshot on disk under diskWriteMu so an immediate process exit after a
// mutation or root change can never serve a pre-mutation snapshot on restart. If atomic
// rewrite fails, it falls back to unlinking the stale cache file and keeps dirty=true; if
// unlinking an existing cache file also fails with a non-ENOENT error, it returns that error
// so mutators never claim durable invalidation while a stale warm record remains on disk.
func (s *Service) invalidateCacheDurable() error {
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()
	s.cache.invalidate()
	flushErr := s.flushDiskCacheLocked(true)
	if flushErr == nil {
		return nil
	}
	unlinkErr := s.unlinkStaleDiskCacheLocked()
	s.cache.mu.Lock()
	s.cache.markDirtyLocked()
	s.cache.mu.Unlock()
	if unlinkErr != nil && !errors.Is(unlinkErr, os.ErrNotExist) {
		return fmt.Errorf("invalidate disk scan cache: flush failed (%w) and fallback unlink failed (%v)", flushErr, unlinkErr)
	}
	return nil
}
