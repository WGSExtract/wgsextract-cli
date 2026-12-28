package library

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// SuggestPreviewMaxEntries bounds directory entries examined during a library
	// suggestion preview scan (matching docs/server.md).
	SuggestPreviewMaxEntries = 1000
	// SuggestPreviewMaxFileBytes bounds individual local VCF candidates for library
	// suggestion previews (4 MiB on disk, matching library_fingerprint.py MAX_FILE_BYTES).
	SuggestPreviewMaxFileBytes int64 = 4 << 20
)

// SuggestPreviewFile is one small local VCF candidate discovered by SuggestPreviewSnapshot.
type SuggestPreviewFile struct {
	ID        string
	Kind      FileKind
	Location  string
	SizeBytes int64
	Status    FileStatus
}

// SuggestPreviewPerson groups small local VCF candidates under one library person ID.
type SuggestPreviewPerson struct {
	ID    string
	Files []SuggestPreviewFile
}

// SuggestPreview holds the bounded, VCF-only library preview sent to library_suggest.py.
type SuggestPreview struct {
	Truncated       bool
	EntriesExamined int
	People          []SuggestPreviewPerson
	Unassigned      []SuggestPreviewFile
}

type suggestPreviewQueueItem struct {
	path        string
	relParts    []string
	depth       int
	root        string
	inheritedWS string
}

type suggestPreviewCandidate struct {
	folder    string
	root      string
	wsFolder  string
	fileID    string
	path      string
	name      string
	size      int64
	oversized bool
}

// SuggestPreviewSnapshot performs a bounded, read-only preview scan for POST /v1/library/suggest.
// It examines at most SuggestPreviewMaxEntries (1,000) directory entries across configured local
// library roots, filters to small (<= 4 MiB) local VCF files by suffix without opening non-VCF
// files or triggering HTS inspection, never mutates the main snapshot cache, and stops
// immediately when ctx is cancelled or reaches its deadline.
func (s *Service) SuggestPreviewSnapshot(ctx context.Context) (*SuggestPreview, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	opts, _ := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	customOnlineHook := isOnlineOnly != nil
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	classifyStorage := opts.ClassifyStoragePath
	if classifyStorage == nil {
		sc, err := NewStorageClassifier(ctx)
		if err != nil {
			return nil, err
		}
		classifyStorage = sc.Classify
	}
	isLocalStoragePath := func(p string) (bool, error) {
		if p == "" || IsNetworkPath(p) {
			return false, nil
		}
		kind, err := classifyStorage(ctx, p)
		if err != nil {
			if cerr := ctx.Err(); cerr != nil {
				return false, cerr
			}
			// Fail closed on classifier error rather than traversing unverified storage.
			return false, nil
		}
		return kind == "", nil
	}

	maxDepth := opts.MaxDepth
	if maxDepth <= 0 {
		maxDepth = MaxDepth
	}
	maxEntries := SuggestPreviewMaxEntries
	if opts.MaxEntries > 0 && opts.MaxEntries < maxEntries {
		maxEntries = opts.MaxEntries
	}
	maxFiles := opts.MaxFiles
	if maxFiles <= 0 {
		maxFiles = MaxFiles
	}

	truncated := false
	catalogVisibilityIncomplete := false

	for _, raw := range opts.AllowedRoots {
		if IsNetworkPath(strings.TrimSpace(raw)) {
			truncated = true
			catalogVisibilityIncomplete = true
		}
	}
	if IsNetworkPath(strings.TrimSpace(opts.MyGenomesRoot)) {
		truncated = true
		catalogVisibilityIncomplete = true
	}

	normRoots := normalizeConfiguredRoots(opts.AllowedRoots)
	normRefRoots := normalizeConfiguredRoots(opts.ReferenceRoots)
	normMG := normalizeConfiguredPath(opts.MyGenomesRoot)
	scanRoots := effectiveScanRoots(normRoots, normMG)

	isWithinAllowedRoot := func(p string) bool {
		for _, r := range normRoots {
			if isPathWithinRoot(p, r) {
				return true
			}
		}
		return false
	}

	isWithinRefRoot := func(dirPath string) bool {
		for _, refRoot := range normRefRoots {
			if isPathWithinRoot(dirPath, refRoot) {
				return true
			}
		}
		return false
	}

	if normMG != "" {
		mgLocal, lerr := isLocalStoragePath(normMG)
		if lerr != nil {
			return nil, lerr
		}
		if !mgLocal {
			truncated = true
			catalogVisibilityIncomplete = true
		}
	}

	var reg *RegistryFile
	if trimmedReg := strings.TrimSpace(opts.RegistryPath); trimmedReg != "" {
		regLocal, lerr := isLocalStoragePath(trimmedReg)
		if lerr != nil {
			return nil, lerr
		}
		if !regLocal {
			truncated = true
			catalogVisibilityIncomplete = true
		} else {
			regRes := ReadRegistryFile(ctx, trimmedReg, isOnlineOnly)
			if err := ctx.Err(); err != nil {
				return nil, err
			}
			switch regRes.Status {
			case RegistryOK:
				reg = regRes.File
			case RegistryOnlineOnly, RegistryUnreadable:
				truncated = true
				catalogVisibilityIncomplete = true
			}
		}
	}

	if catalogVisibilityIncomplete {
		return &SuggestPreview{
			Truncated:       true,
			EntriesExamined: 0,
			People:          []SuggestPreviewPerson{},
			Unassigned:      []SuggestPreviewFile{},
		}, nil
	}

	queue := make([]suggestPreviewQueueItem, 0, len(scanRoots))
	for _, root := range scanRoots {
		if isWithinRefRoot(root) {
			continue
		}
		rootLocal, lerr := isLocalStoragePath(root)
		if lerr != nil {
			return nil, lerr
		}
		if !rootLocal {
			truncated = true
			catalogVisibilityIncomplete = true
			continue
		}
		queue = append(queue, suggestPreviewQueueItem{
			path:  root,
			depth: 0,
			root:  root,
		})
	}

	if catalogVisibilityIncomplete {
		return &SuggestPreview{
			Truncated:       true,
			EntriesExamined: 0,
			People:          []SuggestPreviewPerson{},
			Unassigned:      []SuggestPreviewFile{},
		}, nil
	}

	seenDirs := make(map[string]struct{})
	seenRealDirs := make(map[confined.ObjectID]struct{})
	catalogByFolder := make(map[string]*MyGenomesEntry)
	catalogFileOwner := make(map[string]string)
	catalogFileHidden := make(map[string]bool)
	personFolderByID := make(map[string]string)
	var candidates []suggestPreviewCandidate

	totalEntries := 0
	totalFiles := 0
	var walkErr error

	openConfinedDir := func(root string, relParts []string) (*os.File, error) {
		cur, err := confined.OpenDirNoFollow(root)
		if err != nil {
			return nil, err
		}
		for _, seg := range relParts {
			if err := ctx.Err(); err != nil {
				_ = cur.Close()
				return nil, err
			}
			next, oerr := confined.OpenChildDirNoFollow(cur, seg)
			_ = cur.Close()
			if oerr != nil {
				return nil, oerr
			}
			cur = next
		}
		return cur, nil
	}

	policyErr := dataless.WithoutMaterialization(func() error {
		for head := 0; head < len(queue); head++ {
			if err := ctx.Err(); err != nil {
				walkErr = err
				return nil
			}
			if catalogVisibilityIncomplete {
				break
			}
			if totalEntries >= maxEntries || totalFiles >= maxFiles {
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			item := queue[head]
			if isWithinRefRoot(item.path) {
				continue
			}
			folderID := PathID(item.path)
			if _, dup := seenDirs[folderID]; dup {
				continue
			}

			itemLocal, lerr := isLocalStoragePath(item.path)
			if lerr != nil {
				walkErr = lerr
				return nil
			}
			if !itemLocal {
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}

			dirFD, err := openConfinedDir(item.root, item.relParts)
			if err != nil {
				if cerr := ctx.Err(); cerr != nil {
					walkErr = cerr
					return nil
				}
				if !errors.Is(err, os.ErrNotExist) {
					truncated = true
					catalogVisibilityIncomplete = true
					break
				}
				continue
			}

			dirMeta, merr := confined.FileHandleMeta(dirFD)
			if merr != nil || !dirMeta.IsDir {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			realKey := dirMeta.ObjectID()
			if _, dup := seenRealDirs[realKey]; realKey.Valid() && dup {
				_ = dirFD.Close()
				continue
			}
			seenDirs[folderID] = struct{}{}
			if realKey.Valid() {
				seenRealDirs[realKey] = struct{}{}
			}

			isRef, refBlocked, rerr := isReferenceFolderChecked(
				dirFD,
				filepath.Base(item.path),
				func(child string) (bool, error) {
					return isLocalStoragePath(filepath.Join(item.path, child))
				},
			)
			if rerr != nil {
				_ = dirFD.Close()
				walkErr = rerr
				return nil
			}
			if refBlocked {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			if isRef {
				_ = dirFD.Close()
				continue
			}

			// Classify genome-config.toml BEFORE statting or reading it so a nested
			// mounted catalog file is never touched and fails closed.
			catLocal, clerr := isLocalStoragePath(filepath.Join(item.path, GenomeConfigFileName))
			if clerr != nil {
				_ = dirFD.Close()
				walkErr = clerr
				return nil
			}
			if !catLocal {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}

			// Read optional small genome-config.toml catalog without hydrating cloud files so
			// person ownership and hidden/removed flags match the library model.
			catRes, catStamp := ReadGenomeConfigConfined(ctx, dirFD, item.path, isOnlineOnly)
			if cerr := ctx.Err(); cerr != nil {
				_ = dirFD.Close()
				walkErr = cerr
				return nil
			}
			if catRes.Unreadable {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			if catStamp != nil && catRes.Entry != nil {
				ov := catRes.Entry
				catalogByFolder[item.path] = ov
				pid := PathID(ov.Folder)
				personFolderByID[pid] = ov.Folder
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

			// Classify sample workspace marker BEFORE statting it so a nested mounted
			// workspace file is never touched and fails closed.
			wsLocal, wlerr := isLocalStoragePath(filepath.Join(item.path, WorkspaceFileName))
			if wlerr != nil {
				_ = dirFD.Close()
				walkErr = wlerr
				return nil
			}
			if !wsLocal {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}

			// Detect sample workspace presence via stat only (no file open / no fact reads).
			wsFolder := item.inheritedWS
			if wmeta, werr := confined.StatChildNoFollow(dirFD, WorkspaceFileName); werr == nil && !wmeta.IsSymlink && wmeta.IsRegular {
				wsFolder = item.path
			} else if werr != nil && !errors.Is(werr, os.ErrNotExist) {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}

			// Enumerate directory entries in bounded batches capped to remaining + 1 so
			// huge folders never allocate or scan past the 1,000-entry preview limit.
			remaining := maxEntries - totalEntries
			readCap := remaining + 1
			var rawEntries []os.DirEntry
			ioFailed := false
			for len(rawEntries) < readCap {
				if cerr := ctx.Err(); cerr != nil {
					_ = dirFD.Close()
					walkErr = cerr
					return nil
				}
				batch := readCap - len(rawEntries)
				if batch > readDirBatchSize {
					batch = readDirBatchSize
				}
				chunk, rerr := dirFD.ReadDir(batch)
				if len(chunk) > 0 {
					rawEntries = append(rawEntries, chunk...)
				}
				if rerr != nil {
					if errors.Is(rerr, io.EOF) {
						break
					}
					ioFailed = true
					break
				}
				if len(chunk) == 0 {
					break
				}
			}
			if ioFailed {
				_ = dirFD.Close()
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			if len(rawEntries) > remaining {
				_ = dirFD.Close()
				totalEntries = maxEntries
				truncated = true
				catalogVisibilityIncomplete = true
				break
			}
			sort.Slice(rawEntries, func(i, j int) bool {
				return rawEntries[i].Name() < rawEntries[j].Name()
			})

			for _, de := range rawEntries {
				if cerr := ctx.Err(); cerr != nil {
					_ = dirFD.Close()
					walkErr = cerr
					return nil
				}
				if totalEntries >= maxEntries || totalFiles >= maxFiles {
					truncated = true
					catalogVisibilityIncomplete = true
					break
				}
				totalEntries++

				name := de.Name()
				if name == GenomeConfigFileName || name == WorkspaceFileName || !IsVisibleName(name) {
					continue
				}

				fullPath := filepath.Join(item.path, name)
				if isWithinRefRoot(fullPath) {
					continue
				}
				// Check storage locality BEFORE statting or opening a child entry so nested
				// network/cloud mounts are skipped without touching the mounted filesystem.
				childLocal, clerr := isLocalStoragePath(fullPath)
				if clerr != nil {
					_ = dirFD.Close()
					walkErr = clerr
					return nil
				}
				if !childLocal {
					truncated = true
					catalogVisibilityIncomplete = true
					break
				}

				meta, serr := confined.StatChildNoFollow(dirFD, name)
				if serr != nil {
					if !errors.Is(serr, os.ErrNotExist) {
						truncated = true
						catalogVisibilityIncomplete = true
						break
					}
					continue
				}
				if meta.IsSymlink {
					continue
				}
				if meta.IsDir {
					if item.depth < maxDepth {
						childParts := make([]string, len(item.relParts)+1)
						copy(childParts, item.relParts)
						childParts[len(item.relParts)] = name
						queue = append(queue, suggestPreviewQueueItem{
							path:        fullPath,
							relParts:    childParts,
							depth:       item.depth + 1,
							root:        item.root,
							inheritedWS: wsFolder,
						})
					} else {
						truncated = true
						catalogVisibilityIncomplete = true
						break
					}
					continue
				}
				if !meta.IsRegular {
					continue
				}
				if !isWithinAllowedRoot(fullPath) {
					continue
				}

				// VCF-only suffix filter: skip BAM/CRAM/GVCF/FASTQ/CFASTA/RAW/TXT/CSV/TSV/ZIP
				// and all other non-VCF files without ever opening them or calling HTS sniffers.
				suffixKind, needsContent := ClassifyBySuffix(name)
				if suffixKind != KindVCF || needsContent {
					continue
				}

				onlineOnly := meta.IsOnlineOnly
				if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
					if off, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || off {
						onlineOnly = true
					}
					if cerr := ctx.Err(); cerr != nil {
						_ = dirFD.Close()
						walkErr = cerr
						return nil
					}
				}
				if onlineOnly {
					continue
				}

				oversized := meta.Size > SuggestPreviewMaxFileBytes
				if !oversized {
					totalFiles++
				}
				candidates = append(candidates, suggestPreviewCandidate{
					folder:    item.path,
					root:      item.root,
					wsFolder:  wsFolder,
					fileID:    PathID(fullPath),
					path:      fullPath,
					name:      name,
					size:      meta.Size,
					oversized: oversized,
				})
			}
			_ = dirFD.Close()
		}
		return nil
	})

	if policyErr != nil {
		return nil, policyErr
	}
	if walkErr != nil {
		return nil, walkErr
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}

	// When traversal truncated or catalog discovery was incomplete, unvisited or unreadable
	// sibling/MyGenomes catalogs could hide discovered files. Fail closed by withholding
	// all unverified candidates while keeping Truncated=true so Python reports incomplete.
	if catalogVisibilityIncomplete {
		return &SuggestPreview{
			Truncated:       true,
			EntriesExamined: totalEntries,
			People:          []SuggestPreviewPerson{},
			Unassigned:      []SuggestPreviewFile{},
		}, nil
	}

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

	peopleFiles := make(map[string][]SuggestPreviewFile)
	unassigned := make([]SuggestPreviewFile, 0)

	for _, cand := range candidates {
		enclosingCat, catFolder := findEnclosingCatalog(cand.folder, cand.root)
		var owner string
		assignOwner := false
		if enclosingCat != nil {
			owner = catFolder
			assignOwner = !enclosingCat.Removed
		} else {
			start := cand.folder
			if cand.wsFolder != "" {
				start = cand.wsFolder
			}
			detectedOwner, detected := PersonFolder(start, cand.root)
			if detected {
				owner = detectedOwner
				assignOwner = true
			} else {
				owner = start
				assignOwner = !IsPeopleContainer(start) && !hasUnownedProcessingSegment(cand.folder, cand.root)
			}
		}

		pk := PathKey(cand.path)
		targetPersonID := ""
		targetOwner := owner
		isAssigned := assignOwner
		excludedHidden := false

		if claimedPID, ok := catalogFileOwner[pk]; ok {
			targetPersonID = claimedPID
			isAssigned = true
			targetOwner = personFolderByID[claimedPID]
		} else if isAssigned {
			targetPersonID = PathID(targetOwner)
			if enclosingCat != nil && !enclosingCat.Removed {
				if _, excl := enclosingCat.ExcludedPathKeys[pk]; excl {
					excludedHidden = true
					isAssigned = false
					targetPersonID = ""
				}
			}
		}

		if isAssigned && targetPersonID != "" {
			if reg != nil && reg.People[targetPersonID].Removed {
				isAssigned = false
				targetPersonID = ""
			} else if targetOwner != "" {
				if ov := catalogByFolder[targetOwner]; ov != nil && ov.Removed {
					isAssigned = false
					targetPersonID = ""
				}
			}
		}

		hidden := catalogFileHidden[pk] || excludedHidden
		if reg != nil {
			if vis, ok := reg.Visibility[cand.fileID]; ok && vis.Hidden {
				hidden = true
			}
		}
		if hidden {
			continue
		}

		// Oversized local VCFs (> 4 MiB) are never opened and omitted from candidates,
		// while marking Truncated so library_suggest.py reports incomplete=true.
		if cand.oversized {
			truncated = true
			continue
		}

		item := SuggestPreviewFile{
			ID:        cand.fileID,
			Kind:      KindVCF,
			Location:  cand.path,
			SizeBytes: cand.size,
			Status:    StatusReady,
		}
		if isAssigned && targetPersonID != "" {
			peopleFiles[targetPersonID] = append(peopleFiles[targetPersonID], item)
		} else {
			unassigned = append(unassigned, item)
		}
	}

	personIDs := make([]string, 0, len(peopleFiles))
	for pid := range peopleFiles {
		personIDs = append(personIDs, pid)
	}
	sort.Strings(personIDs)

	people := make([]SuggestPreviewPerson, 0, len(personIDs))
	for _, pid := range personIDs {
		files := peopleFiles[pid]
		sort.Slice(files, func(i, j int) bool {
			li := strings.ToLower(filepath.Base(files[i].Location))
			lj := strings.ToLower(filepath.Base(files[j].Location))
			if li != lj {
				return li < lj
			}
			return files[i].Location < files[j].Location
		})
		people = append(people, SuggestPreviewPerson{
			ID:    pid,
			Files: files,
		})
	}
	sort.Slice(unassigned, func(i, j int) bool {
		return unassigned[i].Location < unassigned[j].Location
	})

	return &SuggestPreview{
		Truncated:       truncated,
		EntriesExamined: totalEntries,
		People:          people,
		Unassigned:      unassigned,
	}, nil
}
