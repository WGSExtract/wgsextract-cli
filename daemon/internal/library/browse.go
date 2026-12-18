package library

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	// MaxBrowseEntries matches MAX_BROWSE_ENTRIES in library_browse.py.
	MaxBrowseEntries = 2_000
	maxSymlinkHops   = 40
)

type dirDevIno struct {
	dev uint64
	ino uint64
}

var (
	invalidBrowsePartRe = regexp.MustCompile(`[:\\\x00-\x1f]`)
	windowsSpecialRe    = regexp.MustCompile(`[<>"/|?*]`)
	windowsReservedRe   = regexp.MustCompile(`(?i)^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)`)
)

// BrowseEntry matches BrowseEntry in src/wgsextract_cli/server/transport.py.
type BrowseEntry struct {
	Root        string `json:"root"`
	Path        string `json:"path"`
	Name        string `json:"name"`
	Kind        string `json:"kind"`
	SizeBytes   *int64 `json:"size_bytes,omitempty"`
	FileVersion string `json:"file_version,omitempty"`
	OnlineOnly  bool   `json:"online_only,omitempty"`
}

// LibraryBrowse matches LibraryBrowse in src/wgsextract_cli/server/transport.py.
type LibraryBrowse struct {
	Entries   []BrowseEntry `json:"entries"`
	Truncated bool          `json:"truncated"`
}

// GenomeSelection matches GenomeSelection in src/wgsextract_cli/server/library_browse.py.
type GenomeSelection struct {
	Root        string
	Path        string
	Kind        FileKind
	Stamp       FileStamp
	Fingerprint string
	FileVersion string
	OnlineOnly  bool
}

func isValidBrowsePart(part string) bool {
	if part == "" || !IsVisibleName(part) || invalidBrowsePartRe.MatchString(part) {
		return false
	}
	if runtime.GOOS == "windows" {
		if strings.HasSuffix(part, ".") || strings.HasSuffix(part, " ") ||
			windowsSpecialRe.MatchString(part) || windowsReservedRe.MatchString(part) {
			return false
		}
	}
	return true
}

func selectBrowseRootAndParts(normRoots []string, rootID, relative string, durable bool) (string, []string, error) {
	var matchedRoot string
	for _, r := range normRoots {
		if PathID(r) == rootID && !IsNetworkPath(r) {
			matchedRoot = r
			break
		}
	}
	if matchedRoot == "" {
		return "", nil, errPathNotAllowed("This location is not available.")
	}
	if !durable && len(relative) > maxBrowsePathLength {
		return "", nil, errPathNotAllowed("This location is not available.")
	}
	var parts []string
	if relative != "" {
		parts = strings.Split(relative, "/")
	}
	if !durable && len(parts) > maxBrowsePathDepth {
		return "", nil, errPathNotAllowed("This location is not available.")
	}
	for _, p := range parts {
		if !isValidBrowsePart(p) {
			return "", nil, errPathNotAllowed("This location is not available.")
		}
	}
	return matchedRoot, parts, nil
}

func isDeviceLinkTarget(raw string) bool {
	return strings.HasPrefix(raw, `\\.\`) || strings.HasPrefix(raw, `\\?\`)
}

// authorizeLinkHop checks rawTarget for forbidden forms (NUL, device, network/UNC,
// Windows drive, or absolute paths outside root) BEFORE any I/O, and returns the
// ordered segment sequence WITHOUT pre-folding ".." across symlink components so
// walkHopsInRootFD resolves each component against pinned directory handles in POSIX order.
func authorizeLinkHop(rawTarget, root string, parentParts []string) ([]string, bool) {
	if rawTarget == "" || strings.ContainsRune(rawTarget, 0) || isDeviceLinkTarget(rawTarget) {
		return nil, false
	}
	if IsNetworkPath(rawTarget) {
		return nil, false
	}
	if len(rawTarget) >= 2 && ((rawTarget[0] >= 'a' && rawTarget[0] <= 'z') || (rawTarget[0] >= 'A' && rawTarget[0] <= 'Z')) && rawTarget[1] == ':' {
		return nil, false
	}
	if filepath.IsAbs(rawTarget) || strings.HasPrefix(rawTarget, "/") || strings.HasPrefix(rawTarget, `\`) {
		cleanRoot := filepath.Clean(root)
		// Normalize only redundant slashes and "." without collapsing ".." across symlinks.
		rawNorm := strings.ReplaceAll(rawTarget, `\`, "/")
		rootSlash := filepath.ToSlash(cleanRoot)
		if rawNorm == rootSlash || strings.TrimRight(rawNorm, "/") == strings.TrimRight(rootSlash, "/") {
			return []string{}, true
		}
		prefix := strings.TrimRight(rootSlash, "/") + "/"
		if !strings.HasPrefix(rawNorm, prefix) {
			return nil, false
		}
		rel := strings.TrimPrefix(rawNorm, prefix)
		var out []string
		depth := 0
		for _, seg := range strings.Split(rel, "/") {
			if seg == "" || seg == "." {
				continue
			}
			if seg == ".." {
				depth--
				if depth < 0 {
					return nil, false
				}
			} else {
				depth++
			}
			out = append(out, seg)
		}
		return out, true
	}
	out := append([]string(nil), parentParts...)
	depth := len(parentParts)
	for _, seg := range strings.Split(rawTarget, "/") {
		if seg == "" || seg == "." {
			continue
		}
		if seg == ".." {
			depth--
			if depth < 0 {
				return nil, false
			}
		} else {
			depth++
		}
		out = append(out, seg)
	}
	return out, true
}

type walkStep struct {
	part    string
	viaLink bool
}

// walkHopsInRootFD walks initialParts under pinned rootFD, authorizing every intra-root symlink hop
// via ReadlinkChild + authorizeLinkHop before touching any target.
// Caller owns all returned ownedFDs (which do NOT include rootFD); the deepest parent dir FD
// is ownedFDs[len-1] if non-empty else rootFD.
func walkHopsInRootFD(
	root string,
	rootFD *os.File,
	initialParts []string,
	fromLink bool,
) (ownedFDs []*os.File, resolvedParts []string, finalMeta confined.FileMeta, err error) {
	closeOwned := func() {
		for i := len(ownedFDs) - 1; i >= 0; i-- {
			_ = ownedFDs[i].Close()
		}
		ownedFDs = nil
	}
	remaining := make([]walkStep, len(initialParts))
	for i, p := range initialParts {
		remaining[i] = walkStep{part: p, viaLink: fromLink}
	}
	var curParts []string
	hops := 0

	for len(remaining) > 0 {
		step := remaining[0]
		remaining = remaining[1:]
		part := step.part
		if part == "" || part == "." {
			continue
		}
		if part == ".." {
			if len(curParts) == 0 {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrOutsideRoot
			}
			curParts = curParts[:len(curParts)-1]
			_ = ownedFDs[len(ownedFDs)-1].Close()
			ownedFDs = ownedFDs[:len(ownedFDs)-1]
			continue
		}
		parentFD := rootFD
		if len(ownedFDs) > 0 {
			parentFD = ownedFDs[len(ownedFDs)-1]
		}
		meta, serr := confined.StatChildNoFollow(parentFD, part)
		if serr != nil {
			closeOwned()
			if step.viaLink {
				return nil, nil, confined.FileMeta{}, confined.ErrSymlink
			}
			return nil, nil, confined.FileMeta{}, serr
		}
		if meta.IsSymlink {
			if !confined.SupportsDirFDLinks() {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrSymlink
			}
			hops++
			if hops > maxSymlinkHops {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrSymlink
			}
			rawTarget, rerr := confined.ReadlinkChild(parentFD, part)
			if rerr != nil {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrSymlink
			}
			nextParts, ok := authorizeLinkHop(rawTarget, root, curParts)
			if !ok {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrSymlink
			}
			closeOwned()
			curParts = nil
			prefix := make([]walkStep, len(nextParts))
			for i, np := range nextParts {
				prefix[i] = walkStep{part: np, viaLink: true}
			}
			remaining = append(prefix, remaining...)
			continue
		}
		if len(remaining) > 0 {
			if !meta.IsDir {
				closeOwned()
				return nil, nil, confined.FileMeta{}, confined.ErrOutsideRoot
			}
			child, oerr := confined.OpenChildDirNoFollow(parentFD, part)
			if oerr != nil {
				closeOwned()
				return nil, nil, confined.FileMeta{}, oerr
			}
			ownedFDs = append(ownedFDs, child)
			curParts = append(curParts, part)
		} else {
			return ownedFDs, append(append([]string(nil), curParts...), part), meta, nil
		}
	}
	if len(curParts) > 0 && len(ownedFDs) > 0 {
		// Trailing ".." popped back to a non-root directory whose FD sits at the top of ownedFDs.
		// Extract its metadata and pop it so ownedFDs contains only the parent chain above curParts[len-1].
		terminalFD := ownedFDs[len(ownedFDs)-1]
		ownedFDs = ownedFDs[:len(ownedFDs)-1]
		termMeta, terr := confined.FileHandleMeta(terminalFD)
		_ = terminalFD.Close()
		if terr != nil {
			closeOwned()
			return nil, nil, confined.FileMeta{}, terr
		}
		return ownedFDs, curParts, termMeta, nil
	}
	rootMeta, rerr := confined.FileHandleMeta(rootFD)
	if rerr != nil {
		closeOwned()
		return nil, nil, confined.FileMeta{}, rerr
	}
	return ownedFDs, curParts, rootMeta, nil
}

// openBrowseDirResolved opens parts under anchored root, following intra-root directory symlinks
// on POSIX with hop-by-hop lexical authorization and (Dev, Ino) cycle detection.
// Returns (rootFD, dirFD, resolvedParts, visited, err); caller must close both rootFD and dirFD
// (when dirFD != rootFD).
func openBrowseDirResolved(root string, parts []string) (*os.File, *os.File, []string, map[dirDevIno]struct{}, error) {
	rootFD, err := confined.OpenDirNoFollow(root)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil, nil, nil, errNotFound("This location is no longer available.")
		}
		return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
	}
	rootMeta, err := confined.FileHandleMeta(rootFD)
	if err != nil {
		_ = rootFD.Close()
		return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
	}
	visited := map[dirDevIno]struct{}{{dev: rootMeta.Dev, ino: rootMeta.Ino}: {}}
	curFD := rootFD
	var curParts []string

	closeAll := func() {
		if curFD != nil && curFD != rootFD {
			_ = curFD.Close()
		}
		_ = rootFD.Close()
	}

	for _, seg := range parts {
		meta, serr := confined.StatChildNoFollow(curFD, seg)
		if serr != nil {
			closeAll()
			if errors.Is(serr, os.ErrNotExist) {
				return nil, nil, nil, nil, errNotFound("This location is no longer available.")
			}
			return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
		}
		if meta.IsSymlink {
			if !confined.SupportsDirFDLinks() {
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			rawTarget, rerr := confined.ReadlinkChild(curFD, seg)
			if rerr != nil {
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			nextParts, ok := authorizeLinkHop(rawTarget, root, curParts)
			if !ok {
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			owned, resolved, targetMeta, werr := walkHopsInRootFD(root, rootFD, nextParts, true)
			if werr != nil || !targetMeta.IsDir {
				for i := len(owned) - 1; i >= 0; i-- {
					_ = owned[i].Close()
				}
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			var nextFD *os.File
			if len(resolved) == 0 {
				for i := len(owned) - 1; i >= 0; i-- {
					_ = owned[i].Close()
				}
				// Symlink back to root is a directory cycle (root is already in visited).
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			parentFD := rootFD
			if len(owned) > 0 {
				parentFD = owned[len(owned)-1]
			}
			nextFD, oerr := confined.OpenChildDirNoFollow(parentFD, resolved[len(resolved)-1])
			for i := len(owned) - 1; i >= 0; i-- {
				_ = owned[i].Close()
			}
			if oerr != nil {
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			nmeta, nerr := confined.FileHandleMeta(nextFD)
			if nerr != nil {
				_ = nextFD.Close()
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			id := dirDevIno{dev: nmeta.Dev, ino: nmeta.Ino}
			if _, cyc := visited[id]; cyc {
				_ = nextFD.Close()
				closeAll()
				return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
			}
			visited[id] = struct{}{}
			if curFD != rootFD {
				_ = curFD.Close()
			}
			curFD = nextFD
			curParts = resolved
			continue
		}
		if !meta.IsDir {
			closeAll()
			return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
		}
		nextFD, oerr := confined.OpenChildDirNoFollow(curFD, seg)
		if oerr != nil {
			closeAll()
			if errors.Is(oerr, os.ErrNotExist) {
				return nil, nil, nil, nil, errNotFound("This location is no longer available.")
			}
			return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
		}
		nmeta, nerr := confined.FileHandleMeta(nextFD)
		if nerr != nil {
			_ = nextFD.Close()
			closeAll()
			return nil, nil, nil, nil, errPathNotAllowed("This location is not available.")
		}
		visited[dirDevIno{dev: nmeta.Dev, ino: nmeta.Ino}] = struct{}{}
		if curFD != rootFD {
			_ = curFD.Close()
		}
		curFD = nextFD
		curParts = append(append([]string(nil), curParts...), seg)
	}
	return rootFD, curFD, curParts, visited, nil
}

// resolveBrowseChild inspects one immediate entry name inside dirFD, following an intra-root
// symlink on POSIX when authorized. Caller must close every handle in closeFDs.
func resolveBrowseChild(
	root string,
	rootFD, dirFD *os.File,
	dirParts []string,
	name string,
	visited map[dirDevIno]struct{},
) (targetParentFD *os.File, closeFDs []*os.File, targetBase string, targetFullPath string, meta confined.FileMeta, err error) {
	meta, err = confined.StatChildNoFollow(dirFD, name)
	if err != nil {
		return nil, nil, "", "", confined.FileMeta{}, err
	}
	if !meta.IsSymlink {
		full := filepath.Join(append(append([]string{root}, dirParts...), name)...)
		return dirFD, nil, name, full, meta, nil
	}
	if !confined.SupportsDirFDLinks() {
		return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
	}
	rawTarget, rerr := confined.ReadlinkChild(dirFD, name)
	if rerr != nil {
		return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
	}
	nextParts, ok := authorizeLinkHop(rawTarget, root, dirParts)
	if !ok {
		return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
	}
	owned, resolved, tmeta, werr := walkHopsInRootFD(root, rootFD, nextParts, true)
	if werr != nil {
		for i := len(owned) - 1; i >= 0; i-- {
			_ = owned[i].Close()
		}
		return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
	}
	if tmeta.IsDir {
		if len(resolved) == 0 {
			for i := len(owned) - 1; i >= 0; i-- {
				_ = owned[i].Close()
			}
			return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
		}
		if _, cyc := visited[dirDevIno{dev: tmeta.Dev, ino: tmeta.Ino}]; cyc {
			for i := len(owned) - 1; i >= 0; i-- {
				_ = owned[i].Close()
			}
			return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
		}
		for i := len(owned) - 1; i >= 0; i-- {
			_ = owned[i].Close()
		}
		full := filepath.Join(append([]string{root}, resolved...)...)
		return nil, nil, resolved[len(resolved)-1], full, tmeta, nil
	}
	if !tmeta.IsRegular || len(resolved) == 0 {
		for i := len(owned) - 1; i >= 0; i-- {
			_ = owned[i].Close()
		}
		return nil, nil, "", "", confined.FileMeta{}, confined.ErrSymlink
	}
	parentFD := rootFD
	if len(owned) > 0 {
		parentFD = owned[len(owned)-1]
	}
	full := filepath.Join(append([]string{root}, resolved...)...)
	return parentFD, owned, resolved[len(resolved)-1], full, tmeta, nil
}

// Browse lists one allowed directory at a time without publishing raw filesystem paths,
// authorizing only intra-root POSIX symlinks hop-by-hop and never materializing cloud placeholders.
func (s *Service) Browse(ctx context.Context, rootID, relative string, allFiles bool) (*LibraryBrowse, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	opts, _ := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	customOnlineHook := opts.IsOnlineOnlyPath != nil
	browseRoots := effectiveBrowseRoots(opts)
	normRoots := normalizeConfiguredRoots(browseRoots)

	if rootID == "" {
		if relative != "" {
			return nil, errPathNotAllowed("This location is not available.")
		}
		// Preserve configured root order (deduped, non-network) for root listing.
		seen := make(map[string]struct{}, len(browseRoots))
		entries := make([]BrowseEntry, 0, len(browseRoots))
		for _, raw := range browseRoots {
			r := normalizeConfiguredPath(raw)
			if r == "" || IsNetworkPath(r) {
				continue
			}
			if _, dup := seen[r]; dup {
				continue
			}
			seen[r] = struct{}{}
			name := filepath.Base(r)
			if name == "" || name == string(filepath.Separator) || name == "." {
				name = "Allowed folder"
			}
			entries = append(entries, BrowseEntry{
				Root: PathID(r),
				Path: "",
				Name: name,
				Kind: "directory",
			})
		}
		return &LibraryBrowse{Entries: entries, Truncated: false}, nil
	}

	root, parts, err := selectBrowseRootAndParts(normRoots, rootID, relative, false)
	if err != nil {
		return nil, err
	}

	rootFD, dirFD, resolvedDirParts, visited, err := openBrowseDirResolved(root, parts)
	if err != nil {
		return nil, err
	}
	defer func() {
		if dirFD != rootFD {
			_ = dirFD.Close()
		}
		_ = rootFD.Close()
	}()

	entries := make([]BrowseEntry, 0, 64)
	truncated := false
	seenCount := 0

	var browseErr error
	_ = dataless.WithoutMaterialization(func() error {
		for {
			if ctx.Err() != nil {
				browseErr = ctx.Err()
				return nil
			}
			names, rerr := dirFD.Readdirnames(readDirBatchSize)
			for _, name := range names {
				if seenCount >= MaxBrowseEntries {
					truncated = true
					return nil
				}
				seenCount++
				if !isValidBrowsePart(name) {
					continue
				}
				childParts := append(append([]string(nil), parts...), name)
				childPath := strings.Join(childParts, "/")
				if len(childParts) > maxBrowsePathDepth || len(childPath) > maxBrowsePathLength {
					truncated = true
					continue
				}

				targetParentFD, closeFDs, targetBase, fullPath, meta, serr := resolveBrowseChild(
					root, rootFD, dirFD, resolvedDirParts, name, visited,
				)
				closeChild := func() {
					for i := len(closeFDs) - 1; i >= 0; i-- {
						_ = closeFDs[i].Close()
					}
				}
				if serr != nil {
					closeChild()
					continue
				}
				if meta.IsDir {
					closeChild()
					entries = append(entries, BrowseEntry{
						Root: rootID,
						Path: childPath,
						Name: name,
						Kind: "directory",
					})
					continue
				}
				if !meta.IsRegular {
					closeChild()
					continue
				}
				if allFiles {
					closeChild()
					sz := meta.Size
					entries = append(entries, BrowseEntry{
						Root:      rootID,
						Path:      childPath,
						Name:      name,
						Kind:      "file",
						SizeBytes: &sz,
					})
					continue
				}

				onlineOnly := meta.IsOnlineOnly
				if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
					if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
						onlineOnly = true
					}
				}

				suffixKind, needsContent := ClassifyBySuffix(name)
				if suffixKind == "" && !needsContent {
					closeChild()
					continue
				}

				if !onlineOnly {
					stamp := stampFromMeta(meta)
					var kind FileKind
					useHeaderCache := name == targetBase
					if cached, ok := s.cache.getHeader(fullPath, stamp); useHeaderCache && ok {
						if !cached.HeaderOnlySkipped {
							kind = cached.Kind
						}
					} else {
						observedAtNs := s.observationNs()
						insp, ierr := inspectChildFile(targetParentFD, filepath.Base(filepath.Dir(fullPath)), targetBase, meta, suffixKind, needsContent)
						if ierr != nil {
							if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
								onlineOnly = true
							} else {
								closeChild()
								continue
							}
						} else if insp.OnlineOnly {
							onlineOnly = true
						} else {
							if useHeaderCache {
								s.cache.putHeader(fullPath, stamp, insp, observedAtNs)
							}
							if !insp.HeaderOnlySkipped {
								kind = insp.Kind
							}
						}
					}
					if !onlineOnly {
						if kind == "" {
							closeChild()
							continue
						}
						fp, ferr := s.getOrComputeBrowseFP(targetParentFD, targetBase, fullPath, stamp)
						closeChild()
						if ferr != nil {
							if errors.Is(ferr, confined.ErrOnlineOnly) || isDatalessReadRefused(ferr) {
								onlineOnly = true
							} else {
								continue
							}
						} else {
							entries = append(entries, BrowseEntry{
								Root:        rootID,
								Path:        childPath,
								Name:        name,
								Kind:        string(kind),
								FileVersion: ComputeFileVersion(fullPath, stamp, fp),
							})
							continue
						}
					} else {
						closeChild()
					}
				} else {
					closeChild()
				}

				if onlineOnly {
					if kind := onlineOnlyKind(suffixKind, needsContent); kind != "" {
						entries = append(entries, BrowseEntry{
							Root:       rootID,
							Path:       childPath,
							Name:       name,
							Kind:       string(kind),
							OnlineOnly: true,
						})
					}
				}
			}
			if errors.Is(rerr, io.EOF) {
				return nil
			}
			if rerr != nil {
				return nil
			}
		}
	})
	if browseErr != nil {
		return nil, browseErr
	}

	sort.Slice(entries, func(i, j int) bool {
		di := entries[i].Kind == "directory"
		dj := entries[j].Kind == "directory"
		if di != dj {
			return di
		}
		li := strings.ToLower(entries[i].Name)
		lj := strings.ToLower(entries[j].Name)
		if li != lj {
			return li < lj
		}
		return entries[i].Name < entries[j].Name
	})

	return &LibraryBrowse{
		Entries:   entries,
		Truncated: truncated,
	}, nil
}

// ResolveGenomeSelection resolves (rootID, relative) through a confined no-follow chain,
// verifying it is a regular local supported genome file and computing its fingerprint and file_version.
func (s *Service) ResolveGenomeSelection(ctx context.Context, rootID, relative string) (*GenomeSelection, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	s.policyMu.RLock()
	defer s.policyMu.RUnlock()
	opts, _ := s.snapshotConfigWithGen()
	isOnlineOnly := opts.IsOnlineOnlyPath
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	normRoots := normalizeConfiguredRoots(effectiveBrowseRoots(opts))
	return s.resolveGenomeSelectionWith(ctx, normRoots, rootID, relative, opts.IsOnlineOnlyPath != nil, isOnlineOnly)
}

func (s *Service) resolveGenomeSelectionWith(
	ctx context.Context,
	normRoots []string,
	rootID, relative string,
	customOnlineHook bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*GenomeSelection, error) {
	root, parts, err := selectBrowseRootAndParts(normRoots, rootID, relative, false)
	if err != nil {
		return nil, err
	}
	if len(parts) == 0 {
		return nil, errUsage("Choose a supported genome file.")
	}
	rootFD, parentFD, resolvedParentParts, visited, err := openBrowseDirResolved(root, parts[:len(parts)-1])
	if err != nil {
		return nil, err
	}
	defer func() {
		if parentFD != rootFD {
			_ = parentFD.Close()
		}
		_ = rootFD.Close()
	}()

	base := parts[len(parts)-1]

	var sel *GenomeSelection
	var selErr error
	_ = dataless.WithoutMaterialization(func() error {
		targetParentFD, closeFDs, targetBase, fullPath, meta, serr := resolveBrowseChild(
			root, rootFD, parentFD, resolvedParentParts, base, visited,
		)
		defer func() {
			for i := len(closeFDs) - 1; i >= 0; i-- {
				_ = closeFDs[i].Close()
			}
		}()
		if serr != nil {
			if errors.Is(serr, os.ErrNotExist) {
				selErr = errNotFound("This location is no longer available.")
			} else {
				selErr = errPathNotAllowed("This location is not available.")
			}
			return nil
		}
		if meta.IsSymlink || !meta.IsRegular {
			selErr = errPathNotAllowed("This location is not available.")
			return nil
		}
		if meta.IsOnlineOnly {
			selErr = errFileOnlineOnly(base)
			return nil
		}
		if customOnlineHook || runtime.GOOS == "windows" {
			if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
				selErr = errFileOnlineOnly(base)
				return nil
			}
		}

		suffixKind, needsContent := ClassifyBySuffix(base)
		if suffixKind == "" && !needsContent {
			selErr = errUsage("Choose a supported genome file.")
			return nil
		}
		insp, ierr := inspectChildFile(targetParentFD, filepath.Base(filepath.Dir(fullPath)), targetBase, meta, suffixKind, needsContent)
		if ierr != nil {
			if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
				selErr = errFileOnlineOnly(base)
			} else if errors.Is(ierr, confined.ErrSymlink) || errors.Is(ierr, confined.ErrNotRegular) {
				selErr = errPathNotAllowed("This location is not available.")
			} else {
				selErr = errFileChanged()
			}
			return nil
		}
		if insp.Kind == "" || insp.HeaderOnlySkipped {
			selErr = errUsage("Choose a supported genome file.")
			return nil
		}

		fp, actualStamp, ferr := ComputeBrowseFingerprint(targetParentFD, targetBase)
		if ferr != nil {
			if errors.Is(ferr, confined.ErrOnlineOnly) || isDatalessReadRefused(ferr) {
				selErr = errFileOnlineOnly(base)
			} else if errors.Is(ferr, confined.ErrSymlink) || errors.Is(ferr, confined.ErrNotRegular) {
				selErr = errPathNotAllowed("This location is not available.")
			} else {
				selErr = errFileChanged()
			}
			return nil
		}
		if actualStamp != stampFromMeta(meta) {
			selErr = errFileChanged()
			return nil
		}

		sel = &GenomeSelection{
			Root:        root,
			Path:        fullPath,
			Kind:        insp.Kind,
			Stamp:       actualStamp,
			Fingerprint: fp,
			FileVersion: ComputeFileVersion(fullPath, actualStamp, fp),
		}
		return nil
	})
	if selErr != nil {
		return nil, selErr
	}
	return sel, nil
}
