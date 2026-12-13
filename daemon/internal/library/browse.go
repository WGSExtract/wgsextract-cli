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
)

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

func openBrowseDirNoFollow(root string, parts []string) (*os.File, error) {
	cur, err := confined.OpenDirNoFollow(root)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, errNotFound("This location is no longer available.")
		}
		return nil, errPathNotAllowed("This location is not available.")
	}
	for _, seg := range parts {
		next, oerr := confined.OpenChildDirNoFollow(cur, seg)
		_ = cur.Close()
		if oerr != nil {
			if errors.Is(oerr, os.ErrNotExist) {
				return nil, errNotFound("This location is no longer available.")
			}
			return nil, errPathNotAllowed("This location is not available.")
		}
		cur = next
	}
	return cur, nil
}

// Browse lists one allowed directory at a time without publishing raw filesystem paths,
// never following symlinks/reparse links and never materializing cloud placeholders.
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

	dirFD, err := openBrowseDirNoFollow(root, parts)
	if err != nil {
		return nil, err
	}
	defer dirFD.Close()

	dirPath := root
	if len(parts) > 0 {
		dirPath = filepath.Join(append([]string{root}, parts...)...)
	}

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

				meta, serr := confined.StatChildNoFollow(dirFD, name)
				if serr != nil || meta.IsSymlink {
					continue
				}
				if meta.IsDir {
					entries = append(entries, BrowseEntry{
						Root: rootID,
						Path: childPath,
						Name: name,
						Kind: "directory",
					})
					continue
				}
				if !meta.IsRegular {
					continue
				}
				if allFiles {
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

				fullPath := filepath.Join(dirPath, name)
				onlineOnly := meta.IsOnlineOnly
				if !onlineOnly && (customOnlineHook || runtime.GOOS == "windows") {
					if o, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || o {
						onlineOnly = true
					}
				}

				suffixKind, needsContent := ClassifyBySuffix(name)
				if suffixKind == "" && !needsContent {
					continue
				}

				if !onlineOnly {
					stamp := stampFromMeta(meta)
					var kind FileKind
					if cached, ok := s.cache.getHeader(fullPath, stamp); ok {
						if !cached.HeaderOnlySkipped {
							kind = cached.Kind
						}
					} else {
						insp, ierr := inspectChildFile(dirFD, filepath.Base(dirPath), name, meta, suffixKind, needsContent)
						if ierr != nil {
							if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
								onlineOnly = true
							} else {
								continue
							}
						} else {
							s.cache.putHeader(fullPath, stamp, insp)
							if !insp.HeaderOnlySkipped {
								kind = insp.Kind
							}
						}
					}
					if !onlineOnly {
						if kind == "" {
							continue
						}
						fp, ferr := s.getOrComputeBrowseFP(dirFD, name, fullPath, stamp)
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
					}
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
	parentFD, err := openBrowseDirNoFollow(root, parts[:len(parts)-1])
	if err != nil {
		return nil, err
	}
	defer parentFD.Close()

	base := parts[len(parts)-1]
	fullPath := filepath.Join(append([]string{root}, parts...)...)

	var sel *GenomeSelection
	var selErr error
	_ = dataless.WithoutMaterialization(func() error {
		meta, serr := confined.StatChildNoFollow(parentFD, base)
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
		insp, ierr := inspectChildFile(parentFD, filepath.Base(filepath.Dir(fullPath)), base, meta, suffixKind, needsContent)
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

		fp, actualStamp, ferr := ComputeBrowseFingerprint(parentFD, base)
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
