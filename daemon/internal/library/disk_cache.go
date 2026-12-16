package library

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const (
	// DiskCacheFilename is the versioned SSD scan cache stored strictly inside the daemon's
	// local state directory (never inside library or NAS folders).
	DiskCacheFilename      = "library-scan-cache.v1.json"
	diskCacheSchemaVersion = 1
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

type diskSnapshot struct {
	Library               *Library `json:"library"`
	Roots                 []string `json:"roots"`
	BrowseRoots           []string `json:"browse_roots"`
	ReferenceRoots        []string `json:"reference_roots,omitempty"`
	MyGenomesRoot         string   `json:"mygenomes_root,omitempty"`
	RegistryPath          string   `json:"registry_path,omitempty"`
	HasDesktopSelections  bool     `json:"has_desktop_selections,omitempty"`
	WithheldRemoteFileIDs []string `json:"withheld_remote_file_ids,omitempty"`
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

func (s *Service) cacheDirConfig() (string, bool) {
	s.cfgMu.RLock()
	cacheDir := strings.TrimSpace(s.opts.CacheDir)
	roots := append([]string(nil), s.opts.AllowedRoots...)
	browseRoots := append([]string(nil), s.opts.BrowseRoots...)
	refRoots := append([]string(nil), s.opts.ReferenceRoots...)
	mgRoot := s.opts.MyGenomesRoot
	s.cfgMu.RUnlock()
	if cacheDir == "" {
		return "", false
	}
	probePath := filepath.Join(cacheDir, DiskCacheFilename)
	normRoots := normalizeConfiguredRoots(roots)
	normMG := normalizeConfiguredPath(mgRoot)
	if stateDirInRoots(probePath, effectiveScanRoots(normRoots, normMG)) {
		return "", false
	}
	if len(browseRoots) > 0 && stateDirInRoots(probePath, normalizeConfiguredRoots(browseRoots)) {
		return "", false
	}
	if len(refRoots) > 0 && stateDirInRoots(probePath, normalizeConfiguredRoots(refRoots)) {
		return "", false
	}
	return cacheDir, true
}

// openSafeCacheDir opens (and when create is true, creates) cacheDir strictly component-by-component
// from the OS volume root using confined no-follow directory handles, refusing every symlink ancestor
// or symlink leaf without ever calling os.MkdirAll or filepath.EvalSymlinks.
func openSafeCacheDir(cacheDir string, create bool) (*os.File, error) {
	trimmed := strings.TrimSpace(cacheDir)
	if trimmed == "" || strings.ContainsRune(trimmed, 0) {
		return nil, os.ErrNotExist
	}
	absDir, err := filepath.Abs(trimmed)
	if err != nil {
		return nil, err
	}
	cleanDir := filepath.Clean(absDir)
	if runtime.GOOS == "darwin" {
		// Map only Apple SIP root symlinks (/var, /tmp -> /private/...) so macOS temp dirs work
		// while still refusing every non-SIP symlink ancestor via OpenChildDirNoFollow.
		if cleanDir == "/var" || strings.HasPrefix(cleanDir, "/var/") {
			cleanDir = "/private" + cleanDir
		} else if cleanDir == "/tmp" || strings.HasPrefix(cleanDir, "/tmp/") {
			cleanDir = "/private" + cleanDir
		}
	}

	vol := filepath.VolumeName(cleanDir)
	volRoot := vol + string(filepath.Separator)
	rest := strings.TrimPrefix(cleanDir, volRoot)
	if rest == cleanDir {
		return nil, confined.ErrOutsideRoot
	}

	cur, err := confined.OpenDirNoFollow(volRoot)
	if err != nil {
		return nil, err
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
	return cur, nil
}

func loadDiskCache(cacheDir string) *diskScanCachePayload {
	dirFD, err := openSafeCacheDir(cacheDir, false)
	if err != nil {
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
	if payload.LastSnapshot != nil && payload.LastSnapshot.Library != nil {
		snap := payload.LastSnapshot.Library.Clone()
		restoreInternalFileFlags(snap, payload.LastSnapshot.WithheldRemoteFileIDs)
		s.cache.warmSnapshot = snap
		s.cache.warmRoots = append([]string(nil), payload.LastSnapshot.Roots...)
		s.cache.warmBrowseRoots = append([]string(nil), payload.LastSnapshot.BrowseRoots...)
		s.cache.warmRefRoots = append([]string(nil), payload.LastSnapshot.ReferenceRoots...)
		s.cache.warmMyGenomesRoot = payload.LastSnapshot.MyGenomesRoot
		s.cache.warmRegistryPath = payload.LastSnapshot.RegistryPath
		s.cache.warmHasDesktopSelections = payload.LastSnapshot.HasDesktopSelections
	}
}

func (s *Service) buildDiskCachePayload() *diskScanCachePayload {
	s.cache.mu.Lock()
	defer s.cache.mu.Unlock()

	s.cache.dirty = false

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
	case s.cache.lastDesktopSnapshot != nil:
		snap := s.cache.lastDesktopSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Roots:                 append([]string(nil), s.cache.lastRoots...),
			BrowseRoots:           append([]string(nil), s.cache.lastBrowseRoots...),
			ReferenceRoots:        append([]string(nil), s.cache.lastRefRoots...),
			MyGenomesRoot:         s.cache.lastMyGenomesRoot,
			RegistryPath:          s.cache.lastRegistryPath,
			HasDesktopSelections:  true,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	case s.cache.lastSnapshot != nil:
		snap := s.cache.lastSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Roots:                 append([]string(nil), s.cache.lastRoots...),
			BrowseRoots:           append([]string(nil), s.cache.lastBrowseRoots...),
			ReferenceRoots:        append([]string(nil), s.cache.lastRefRoots...),
			MyGenomesRoot:         s.cache.lastMyGenomesRoot,
			RegistryPath:          s.cache.lastRegistryPath,
			HasDesktopSelections:  false,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	case s.cache.warmSnapshot != nil:
		snap := s.cache.warmSnapshot.Clone()
		payload.LastSnapshot = &diskSnapshot{
			Library:               snap,
			Roots:                 append([]string(nil), s.cache.warmRoots...),
			BrowseRoots:           append([]string(nil), s.cache.warmBrowseRoots...),
			ReferenceRoots:        append([]string(nil), s.cache.warmRefRoots...),
			MyGenomesRoot:         s.cache.warmMyGenomesRoot,
			RegistryPath:          s.cache.warmRegistryPath,
			HasDesktopSelections:  s.cache.warmHasDesktopSelections,
			WithheldRemoteFileIDs: collectWithheldRemoteIDs(snap),
		}
	}

	return payload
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
		if len(trimmed.Headers) > 1 {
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
// admission, containment re-verification, and atomic rename against root/option changes.
func (s *Service) flushDiskCacheLocked(forceIfExists bool) error {
	cacheDir, ok := s.cacheDirConfig()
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

	dirFD, err := openSafeCacheDir(cacheDir, dirty)
	if err != nil {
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

	// Re-verify containment before building and writing the payload.
	if _, stillOK := s.cacheDirConfig(); !stillOK {
		s.cache.mu.Lock()
		s.cache.dirty = false
		s.cache.mu.Unlock()
		return nil
	}

	payload := s.buildDiskCachePayload()
	data, fits := marshalBoundedDiskCache(payload)
	if !fits {
		return nil
	}

	return confined.WriteFileAtomicInDir(dirFD, DiskCacheFilename, data, 0o600)
}

// invalidateCacheDurable clears in-memory snapshots/directories and synchronously drops any
// persisted last_snapshot on disk under diskWriteMu so an immediate process exit after a
// mutation or root change can never serve a pre-mutation snapshot on restart.
func (s *Service) invalidateCacheDurable() {
	s.diskWriteMu.Lock()
	defer s.diskWriteMu.Unlock()
	s.cache.invalidate()
	_ = s.flushDiskCacheLocked(true)
}
