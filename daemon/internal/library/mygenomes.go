package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"unicode/utf8"

	toml "github.com/pelletier/go-toml/v2"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	GenomeConfigFileName = "genome-config.toml"
	WorkspaceFileName    = "wgsextract.sample.toml"
	WorkspaceSchemaID    = "wgsextract.sample/1"
	WorkspaceSchemaPref  = "wgsextract.sample/"
	WorkspaceSchemaVer   = 1

	fingerprintPrefix   = "wgse-fp1:"
	fingerprintBlock    = 1 << 20 // 1 MiB
	fullFingerprintMax  = 3 * fingerprintBlock
	depthSampledMethod  = "sampled_windows"
	sexDetectorVersion  = 8
	buildDetectorVer    = 4
	coverageDetectorVer = 2
)

var (
	validRoles = map[string]struct{}{
		"fastq":      {},
		"alignment":  {},
		"vcf":        {},
		"microarray": {},
		"fasta":      {},
		"other":      {},
	}

	genomeRoles = map[string]struct{}{
		"fastq":      {},
		"alignment":  {},
		"vcf":        {},
		"microarray": {},
		"fasta":      {},
	}

	primarySlotKeys = []string{"alignment", "vcf", "fastq_r1", "fastq_r2"}

	// Matches _GENERATED_DIR and _GENERATED_NAME in core/mygenomes/files.py.
	generatedDirRe  = regexp.MustCompile(`(?i)^(?:wgse(?:[_v][\w.-]*)?|stats)$`)
	generatedNameRe = regexp.MustCompile(
		`(?i)_(?:CombinedKit|AllSNPs|All_SNPs|23andMe_V\d+|Ancestry(?:DNA)?_V\d+|FTDNA_V\d+|` +
			`MyHeritage_V\d+|LDNA_V\d+|LivingDNA_V\d+|idxstats|header|wescvg|bincvg|` +
			`coverage|binstats|wesstats|stats|VarQC|markdup|fastqc|flagstat|mtdna|` +
			`chrM|chrMT|chrY|chrX|Yonly|Monly|Xonly|unmapped|subset|sorted|bgzf|\d+%)` +
			`(?:\.|_|$)|\.wgse_info\.json$|\.result\.json$|_WGSEv\d+\w*?_`,
	)

	sexAliases = map[string]string{
		"m":       "Male",
		"male":    "Male",
		"f":       "Female",
		"female":  "Female",
		"other":   "Other",
		"unk":     "Unknown",
		"unknown": "Unknown",
	}
)

// CatalogFileRecord represents one [[files]] table from genome-config.toml.
type CatalogFileRecord struct {
	Path    string
	Role    string
	Origin  Origin
	Size    *int64
	Mtime   *int64
	Added   string
	User    bool
	Archive bool
	Hidden  bool
	Stats   map[string]any
}

// MyGenomesEntry represents a parsed genome-config.toml in an entry folder.
type MyGenomesEntry struct {
	Folder           string
	Name             string
	Kind             string
	SampleID         string
	FirstTested      string
	Created          string
	Note             string
	Relationship     string
	Removed          bool
	Files            []CatalogFileRecord
	Excluded         []string
	PrimaryBySlot    map[string]string // slot -> resolved absolute path
	PrimaryByPathKey map[string]string // pathKey(path) -> slot
	OriginByPathKey  map[string]Origin // pathKey(path) -> Origin
	ExcludedPathKeys map[string]struct{}
	ConfigStamp      *FileStamp
	configDigest     [sha256.Size]byte // Exact confined read, not persisted in the scan cache.
	ConfigOnlineOnly bool
	Malformed        bool
	Raw              map[string]any
}

// FileIdentity captures the verified kernel identity of a regular file.
type FileIdentity struct {
	Dev uint64
	Ino uint64
	// See confined.FileMeta: the complete Windows file ID when Ino can't hold it.
	Ino128            string
	Ino128Unavailable bool
}

// partialID is a file's 64-bit index. Another file on a ReFS volume may share
// it, so a match only ever protects a file.
type partialID struct {
	dev uint64
	ino uint64
}

func (id partialID) Valid() bool {
	return id.dev != 0 || id.ino != 0
}

func (id FileIdentity) Valid() bool {
	return id.partial().Valid()
}

func fileIdentityFromStamp(s FileStamp) FileIdentity {
	return FileIdentity{Dev: s.Dev, Ino: s.Ino, Ino128: s.Ino128, Ino128Unavailable: s.Ino128Unavailable}
}

func (id FileIdentity) partial() partialID {
	return partialID{dev: id.Dev, ino: id.Ino}
}

func (id FileIdentity) complete() (confined.ObjectID, bool) {
	return confined.FileMeta{
		Dev: id.Dev, Ino: id.Ino, Ino128: id.Ino128, Ino128Unavailable: id.Ino128Unavailable,
	}.CompleteID()
}

type catalogProtectionIndex struct {
	labIdentities         map[partialID]struct{}
	generatedIdentities   map[confined.ObjectID]struct{}
	registryLabIdentities map[partialID]struct{}
	excludedIdentities    map[partialID]struct{}
	labPathKeys           map[string]struct{}
	excludedPathKeys      map[string]struct{}
	ambiguousLabFoldKeys  map[string]struct{}
}

func (p *catalogProtectionIndex) isProtectedLab(filePath string, id FileIdentity) bool {
	if p == nil {
		return false
	}
	pk := PathKey(filePath)
	if _, ok := p.labPathKeys[pk]; ok {
		return true
	}
	if _, ok := p.excludedPathKeys[pk]; ok {
		return true
	}
	if id.Valid() {
		if _, ok := p.labIdentities[id.partial()]; ok {
			return true
		}
		if _, ok := p.registryLabIdentities[id.partial()]; ok {
			return true
		}
		if _, ok := p.excludedIdentities[id.partial()]; ok {
			return true
		}
	}
	if _, ok := p.ambiguousLabFoldKeys[strings.ToLower(filepath.Clean(filePath))]; ok {
		return true
	}
	return false
}

func isPathWithinRootFold(path, root string) bool {
	cleanPath := strings.ToLower(filepath.Clean(path))
	cleanRoot := strings.ToLower(filepath.Clean(root))
	rel, err := filepath.Rel(cleanRoot, cleanPath)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func isPathWithinAnyRootFold(path string, roots []string) bool {
	for _, r := range roots {
		if r != "" && isPathWithinRootFold(path, r) {
			return true
		}
	}
	return false
}

func statLocalPathNoFollow(absPath string) (confined.FileMeta, error) {
	cleaned := filepath.Clean(absPath)
	if !filepath.IsAbs(cleaned) || IsNetworkPath(cleaned) || strings.ContainsRune(cleaned, 0) {
		return confined.FileMeta{}, confined.ErrOutsideRoot
	}
	dir := filepath.Dir(cleaned)
	base := filepath.Base(cleaned)
	if dir == cleaned || base == "" || base == "." || base == ".." {
		return confined.FileMeta{}, confined.ErrOutsideRoot
	}
	var meta confined.FileMeta
	var statErr error
	_ = dataless.WithoutMaterialization(func() error {
		dirFD, derr := confined.OpenDirNoFollow(dir)
		if derr != nil {
			statErr = derr
			return nil
		}
		defer dirFD.Close()
		meta, statErr = confined.StatChildNoFollow(dirFD, base)
		return nil
	})
	return meta, statErr
}

// buildCatalogProtectionIndex resolves explicit catalog lab/excluded paths against their
// verified filesystem (dev, ino) identities without following symlinks or hydrating cloud files,
// and records case-fold ambiguous aliases when a lab/excluded path cannot be stat'd.
func buildCatalogProtectionIndex(overlays []*MyGenomesEntry, scanRoots []string) *catalogProtectionIndex {
	idx := &catalogProtectionIndex{
		labIdentities:         make(map[partialID]struct{}),
		generatedIdentities:   make(map[confined.ObjectID]struct{}),
		registryLabIdentities: make(map[partialID]struct{}),
		excludedIdentities:    make(map[partialID]struct{}),
		labPathKeys:           make(map[string]struct{}),
		excludedPathKeys:      make(map[string]struct{}),
		ambiguousLabFoldKeys:  make(map[string]struct{}),
	}
	idx.addCatalogs(context.Background(), overlays, scanRoots)
	return idx
}

func (idx *catalogProtectionIndex) addCatalogs(ctx context.Context, overlays []*MyGenomesEntry, scanRoots []string) {
	for _, ov := range overlays {
		if ov == nil {
			continue
		}
		for _, cf := range ov.Files {
			if ctx.Err() != nil {
				return
			}
			if cf.Path == "" {
				continue
			}
			pk := PathKey(cf.Path)
			if cf.Origin == OriginLab {
				idx.labPathKeys[pk] = struct{}{}
			}
			if !isPathWithinAnyRootFold(cf.Path, scanRoots) {
				continue
			}
			meta, err := statLocalPathNoFollow(cf.Path)
			if err == nil && meta.IsRegular && !meta.IsSymlink {
				id := fileIdentityFromStamp(stampFromMeta(meta))
				switch cf.Origin {
				case OriginLab:
					if id.Valid() {
						idx.labIdentities[id.partial()] = struct{}{}
					}
				case OriginGenerated:
					if full, ok := id.complete(); ok {
						idx.generatedIdentities[full] = struct{}{}
					}
				}
			} else if err != nil && !errors.Is(err, os.ErrNotExist) && cf.Origin == OriginLab {
				idx.ambiguousLabFoldKeys[strings.ToLower(filepath.Clean(cf.Path))] = struct{}{}
			}
		}
		for _, ex := range ov.Excluded {
			if ctx.Err() != nil {
				return
			}
			resolved := resolveCatalogPath(ov.Folder, ex)
			if resolved == "" {
				continue
			}
			idx.excludedPathKeys[PathKey(resolved)] = struct{}{}
			if !isPathWithinAnyRootFold(resolved, scanRoots) {
				continue
			}
			meta, err := statLocalPathNoFollow(resolved)
			if err == nil && meta.IsRegular && !meta.IsSymlink {
				id := fileIdentityFromStamp(stampFromMeta(meta))
				if id.Valid() {
					idx.excludedIdentities[id.partial()] = struct{}{}
				}
			} else if err != nil && !errors.Is(err, os.ErrNotExist) {
				idx.ambiguousLabFoldKeys[strings.ToLower(filepath.Clean(resolved))] = struct{}{}
			}
		}
	}
}

// isGenomeWorkspaceFolder classifies whether folder holds folder-wide person overrides
// (sex) consistently for both SampleWorkspace reads and writes.
func isGenomeWorkspaceFolder(folder string, hasCatalog bool, normMG string) bool {
	return hasCatalog || (normMG != "" && folder != normMG && isPathWithinRoot(folder, normMG))
}

// CatalogReadResult distinguishes missing vs unreadable/online-only genome-config.toml.
type CatalogReadResult struct {
	Err        error // Non-nil when Unreadable, for migration diagnostics.
	Entry      *MyGenomesEntry
	Unreadable bool
	OnlineOnly bool
}

// SampleWorkspace represents a parsed wgsextract.sample.toml document.
type SampleWorkspace struct {
	Folder         string
	IsGenomeFolder bool
	Valid          bool
	OnlineOnly     bool
	Problem        string
	FolderOverride map[string]string
	FileOverrides  map[string]fileOverrideEntry
	Detected       map[string]detectedFileEntry
}

type fileOverrideEntry struct {
	Fingerprint string
	Values      map[string]string
}

type detectedFileEntry struct {
	Fingerprint string
	Facts       map[string]recordedFact
}

type recordedFact struct {
	Value      any
	Method     string
	Confidence string
	Version    int
	HasVersion bool
}

// RegistrationReplay stores an idempotent registration replay entry in library.json.
type RegistrationReplay struct {
	Request  string `json:"request"`
	PersonID string `json:"person_id"`
	FileID   string `json:"file_id"`
	Version  string `json:"version,omitempty"`
}

// RemovedPrimaryRecord stores registry primary slots held by a file before unlisting.
type RemovedPrimaryRecord struct {
	PersonID string            `json:"person_id"`
	Slots    []string          `json:"slots"`
	Mate     map[string]string `json:"mate,omitempty"`
}

// RegistryFile mirrors library.json persisted by LibraryRegistry.
type RegistryFile struct {
	Revision     string                        `json:"revision"`
	Assignments  map[string]RegistryAssignment `json:"assignments"`
	People       map[string]RegistryPerson     `json:"people"`
	Visibility   map[string]RegistryVisEntry   `json:"visibility"`
	Origins      map[string]Origin             `json:"origins,omitempty"`
	Registration *RegistrationReplay           `json:"registration"`
}

// RegistryAssignment stores a persisted file-to-person assignment in library.json.
type RegistryAssignment struct {
	Person      string `json:"person"`
	Name        string `json:"name"`
	Fingerprint string `json:"fingerprint"`
	Location    string `json:"location,omitempty"`
	Root        string `json:"root,omitempty"`
	Path        string `json:"path,omitempty"`
}

// RegistryReadStatus distinguishes an absent library.json from an unavailable/unreadable policy.
type RegistryReadStatus int

const (
	RegistryAbsent RegistryReadStatus = iota
	RegistryOK
	RegistryOnlineOnly
	RegistryUnreadable
)

// RegistryReadResult reports both parsed registry contents and whether policy metadata could be verified.
type RegistryReadResult struct {
	Status RegistryReadStatus
	File   *RegistryFile
	Stamp  *FileStamp
	Err    error
}

// RegistryPerson stores persisted person metadata edits in library.json.
type RegistryPerson struct {
	Name         string            `json:"name,omitempty"`
	Note         string            `json:"note,omitempty"`
	Relationship string            `json:"relationship,omitempty"`
	Created      bool              `json:"created,omitempty"`
	FirstTested  string            `json:"first_tested,omitempty"`
	Primary      map[string]string `json:"primary,omitempty"`
	Removed      bool              `json:"removed,omitempty"`
}

// RegistryVisEntry stores persisted file visibility state in library.json.
type RegistryVisEntry struct {
	Location  string                `json:"location"`
	Hidden    bool                  `json:"hidden"`
	MyGenomes map[string]any        `json:"mygenomes,omitempty"`
	Primary   *RemovedPrimaryRecord `json:"primary,omitempty"`
}

// PathKey normalizes a path for case-consistent comparison on the current platform,
// matching core/mygenomes/catalog.py:path_key().
func PathKey(p string) string {
	clean := filepath.Clean(p)
	if runtime.GOOS == "windows" {
		return strings.ToLower(clean)
	}
	return clean
}

// IsNetworkPath rejects UNC / SMB paths (\\server\share or //server/share).
func IsNetworkPath(p string) bool {
	return strings.HasPrefix(p, `\\`) || strings.HasPrefix(p, `//`)
}

// readConfinedChildBytes reads a bounded regular child file inside parentFD without
// following symlinks, without blocking on FIFOs, and without hydrating cloud placeholders.
func withExtensionReplaced(base, newSuffix string) string {
	ext := filepath.Ext(base)
	if ext == "" {
		return base + newSuffix
	}
	return base[:len(base)-len(ext)] + newSuffix
}

// companionIndexNamesForFile returns the finite set of supported adjacent index sidecar
// filenames for a verified genomic FileKind (matching library_mygenomes.py:520-533).
func companionIndexNamesForFile(base string, kind FileKind) []string {
	lower := strings.ToLower(base)
	if kind == KindCFASTA || kind == KindHFASTA {
		out := []string{base + ".fai"}
		if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			out = append(out, base+".gzi")
		}
		return out
	}
	var suffixes []string
	switch kind {
	case KindBAM:
		suffixes = []string{".bai", ".csi"}
	case KindCRAM:
		suffixes = []string{".crai", ".csi"}
	case KindVCF, KindGVCF:
		suffixes = []string{".tbi", ".csi", ".idx"}
	default:
		return nil
	}
	seen := make(map[string]struct{}, len(suffixes)*2)
	out := make([]string, 0, len(suffixes)*2)
	for _, suf := range suffixes {
		for _, cand := range []string{base + suf, withExtensionReplaced(base, suf)} {
			if cand == base {
				continue
			}
			if _, dup := seen[cand]; dup {
				continue
			}
			seen[cand] = struct{}{}
			out = append(out, cand)
		}
	}
	return out
}

// CatalogAllowedInputPaths returns exact canonicalized PathKey entries for visible,
// verified regular local genomic files (and their existing adjacent index sidecars)
// catalogued in non-removed My Genomes entries under myGenomesRoot (up to depth 2,
// covering both <root>/<entry> and <root>/Microarray Singlets/<tester>).
// Never follows symlinks, never hydrates cloud files, and never grants parent directories.
func CatalogAllowedInputPaths(ctx context.Context, myGenomesRoot string) map[string]struct{} {
	if strings.TrimSpace(myGenomesRoot) == "" {
		return nil
	}
	normRoot := normalizeConfiguredPath(myGenomesRoot)
	if normRoot == "" || IsNetworkPath(normRoot) {
		return nil
	}
	rootFD, err := confined.OpenDirNoFollow(normRoot)
	if err != nil {
		return nil
	}
	defer rootFD.Close()

	allowed := make(map[string]struct{})
	var walkCatalogDirs func(dirFD *os.File, dirPath string, depth int)
	walkCatalogDirs = func(dirFD *os.File, dirPath string, depth int) {
		if ctx != nil && ctx.Err() != nil {
			return
		}
		if depth > 0 {
			res, _ := ReadGenomeConfigConfined(ctx, dirFD, dirPath, nil)
			entry := res.Entry
			if entry != nil && !entry.Malformed && !entry.ConfigOnlineOnly && !entry.Removed {
				for _, rec := range entry.Files {
					if rec.Hidden {
						continue
					}
					if _, ok := genomeRoles[rec.Role]; !ok {
						continue
					}
					if rec.Path == "" || IsNetworkPath(rec.Path) || !filepath.IsAbs(rec.Path) {
						continue
					}
					cleaned := filepath.Clean(rec.Path)
					key := PathKey(cleaned)
					if _, excl := entry.ExcludedPathKeys[key]; excl {
						continue
					}
					parentDir := filepath.Dir(cleaned)
					base := filepath.Base(cleaned)
					if !IsVisibleName(base) {
						continue
					}
					suffixKind, needsContent := ClassifyBySuffix(base)
					if suffixKind == "" && !needsContent {
						continue
					}
					parentFD, oerr := confined.OpenDirNoFollow(parentDir)
					if oerr != nil {
						continue
					}
					meta, serr := confined.StatChildNoFollow(parentFD, base)
					if serr == nil && !meta.IsSymlink && meta.IsRegular {
						verifiedKind := suffixKind
						grantOK := true
						if needsContent {
							if meta.IsOnlineOnly {
								verifiedKind = onlineOnlyKind(suffixKind, needsContent)
								grantOK = verifiedKind != ""
							} else {
								var insp inspectedFile
								var ierr error
								_ = dataless.WithoutMaterialization(func() error {
									insp, ierr = inspectChildFile(parentFD, filepath.Base(parentDir), base, meta, suffixKind, needsContent)
									return nil
								})
								if ierr != nil {
									if errors.Is(ierr, confined.ErrOnlineOnly) || isDatalessReadRefused(ierr) {
										verifiedKind = onlineOnlyKind(suffixKind, needsContent)
										grantOK = verifiedKind != ""
									} else {
										grantOK = false
									}
								} else if insp.OnlineOnly {
									verifiedKind = onlineOnlyKind(suffixKind, needsContent)
									grantOK = verifiedKind != ""
								} else if insp.HeaderOnlySkipped || insp.Kind == "" {
									grantOK = false
								} else {
									verifiedKind = insp.Kind
								}
							}
						}
						if grantOK && verifiedKind != "" {
							allowed[key] = struct{}{}
							for _, idxName := range companionIndexNamesForFile(base, verifiedKind) {
								if im, iserr := confined.StatChildNoFollow(parentFD, idxName); iserr == nil && !im.IsSymlink && im.IsRegular {
									allowed[PathKey(filepath.Join(parentDir, idxName))] = struct{}{}
								}
							}
						}
					}
					_ = parentFD.Close()
				}
			}
		}
		if depth >= 2 {
			return
		}
		names, rerr := dirFD.Readdirnames(-1)
		if rerr != nil && len(names) == 0 {
			return
		}
		for _, name := range names {
			if !IsVisibleName(name) {
				continue
			}
			meta, serr := confined.StatChildNoFollow(dirFD, name)
			if serr != nil || meta.IsSymlink || !meta.IsDir {
				continue
			}
			childFD, oerr := confined.OpenChildDirNoFollow(dirFD, name)
			if oerr != nil {
				continue
			}
			walkCatalogDirs(childFD, filepath.Join(dirPath, name), depth+1)
			_ = childFD.Close()
		}
	}
	walkCatalogDirs(rootFD, normRoot, 0)
	return allowed
}

func readConfinedChildBytes(
	ctx context.Context,
	parentFD *os.File,
	parentPath, name string,
	maxBytes int64,
	isOnlineOnly func(context.Context, string) (bool, error),
) (data []byte, stamp FileStamp, onlineOnly bool, exists bool, err error) {
	if ctx == nil {
		ctx = context.Background()
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	meta, serr := confined.StatChildNoFollow(parentFD, name)
	if serr != nil {
		if errors.Is(serr, os.ErrNotExist) {
			return nil, FileStamp{}, false, false, nil
		}
		return nil, FileStamp{}, false, false, serr
	}
	if meta.IsSymlink {
		return nil, FileStamp{}, false, true, confined.ErrSymlink
	}
	if !meta.IsRegular {
		return nil, FileStamp{}, false, true, confined.ErrNotRegular
	}
	stamp = stampFromMeta(meta)
	if meta.IsOnlineOnly {
		return nil, stamp, true, true, nil
	}
	fullPath := filepath.Join(parentPath, name)
	if online, oerr := isOnlineOnly(ctx, fullPath); oerr != nil || online {
		return nil, stamp, true, true, nil
	}
	if maxBytes > 0 && meta.Size > maxBytes {
		return nil, stamp, false, true, confined.ErrTooLarge
	}

	var buf []byte
	var handleOnline bool
	rerr := dataless.WithoutMaterialization(func() error {
		f, oerr := confined.OpenChildFileNoFollow(parentFD, name, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		fmeta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !fmeta.IsRegular {
			return confined.ErrNotRegular
		}
		if fmeta.IsOnlineOnly {
			handleOnline = true
			return nil
		}
		if maxBytes > 0 && fmeta.Size > maxBytes {
			return confined.ErrTooLarge
		}
		b, readErr := io.ReadAll(io.LimitReader(f, maxBytes+1))
		if readErr != nil {
			return readErr
		}
		if maxBytes > 0 && int64(len(b)) > maxBytes {
			return confined.ErrTooLarge
		}
		stamp = stampFromMeta(fmeta)
		buf = b
		return nil
	})
	if handleOnline {
		return nil, stamp, true, true, nil
	}
	if rerr != nil {
		if isDatalessReadRefused(rerr) {
			return nil, stamp, true, true, nil
		}
		return nil, stamp, false, true, rerr
	}
	return buf, stamp, false, true, nil
}

// ReadGenomeConfigConfined reads and parses genome-config.toml from an open directory handle
// without following symlinks, without hydrating online-only files, and handling invalid UTF-8 cleanly (#2665).
func ReadGenomeConfigConfined(
	ctx context.Context,
	dirFD *os.File,
	folderPath string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (CatalogReadResult, *FileStamp) {
	data, stamp, onlineOnly, exists, err := readConfinedChildBytes(
		ctx, dirFD, folderPath, GenomeConfigFileName, MaxCatalogBytes, isOnlineOnly,
	)
	if !exists && err == nil {
		return CatalogReadResult{}, nil
	}
	stCopy := stamp
	if onlineOnly {
		return CatalogReadResult{
			Entry: &MyGenomesEntry{
				Folder:           folderPath,
				Name:             filepath.Base(folderPath),
				PrimaryBySlot:    make(map[string]string),
				PrimaryByPathKey: make(map[string]string),
				OriginByPathKey:  make(map[string]Origin),
				ExcludedPathKeys: make(map[string]struct{}),
				ConfigStamp:      &stCopy,
				ConfigOnlineOnly: true,
				Raw:              map[string]any{},
			},
			Unreadable: true,
			OnlineOnly: true,
			Err:        errors.New("genome-config.toml is online-only or its read was refused"),
		}, &stCopy
	}
	if err != nil {
		return CatalogReadResult{Unreadable: true, Err: err}, &stCopy
	}
	// Reject invalid UTF-8 cleanly (#2665) instead of letting TOML parsing fail unpredictably.
	if !utf8.Valid(data) {
		return CatalogReadResult{Unreadable: true, Err: errors.New("genome-config.toml is not valid UTF-8")}, &stCopy
	}
	var raw map[string]any
	if err := toml.Unmarshal(data, &raw); err != nil {
		return CatalogReadResult{Unreadable: true, Err: fmt.Errorf("invalid genome-config.toml TOML: %w", err)}, &stCopy
	}
	entry, malformed := parseGenomeConfigMap(folderPath, raw)
	entry.ConfigStamp = &stCopy
	entry.configDigest = sha256.Sum256(data)
	if malformed {
		return CatalogReadResult{
			Entry:      entry,
			Unreadable: true,
			Err:        errors.New("malformed genome-config.toml tables"),
		}, &stCopy
	}
	return CatalogReadResult{Entry: entry}, &stCopy
}

func parseGenomeConfigMap(folderPath string, raw map[string]any) (*MyGenomesEntry, bool) {
	if raw == nil {
		raw = map[string]any{}
	}
	malformed := false
	entryTable := map[string]any{}
	if rawEntry, exists := raw["entry"]; exists && rawEntry != nil {
		if m, ok := rawEntry.(map[string]any); ok {
			entryTable = m
		} else {
			malformed = true
		}
	}

	entry := &MyGenomesEntry{
		Folder:           folderPath,
		Name:             filepath.Base(folderPath),
		Kind:             "genome",
		PrimaryBySlot:    make(map[string]string),
		PrimaryByPathKey: make(map[string]string),
		OriginByPathKey:  make(map[string]Origin),
		ExcludedPathKeys: make(map[string]struct{}),
		Raw:              raw,
	}

	if v, ok := entryTable["name"].(string); ok && strings.TrimSpace(v) != "" {
		entry.Name = v
	}
	if v, ok := entryTable["kind"].(string); ok && (v == "genome" || v == "microarray") {
		entry.Kind = v
	}
	if v, ok := entryTable["sample_id"].(string); ok {
		entry.SampleID = v
	}
	if v, ok := entryTable["first_tested"].(string); ok {
		entry.FirstTested = v
	}
	if v, ok := entryTable["created"].(string); ok {
		entry.Created = v
	}
	if v, ok := entryTable["note"].(string); ok {
		entry.Note = v
	}
	if v, ok := entryTable["relationship"].(string); ok {
		entry.Relationship = v
	}
	if v, ok := entryTable["removed"].(bool); ok {
		entry.Removed = v
	}
	if rawExcl, exists := entryTable["excluded"]; exists && rawExcl != nil {
		slice, ok := rawExcl.([]any)
		if !ok {
			malformed = true
		} else {
			for _, item := range slice {
				if s, ok := item.(string); ok && s != "" && !strings.ContainsRune(s, 0) {
					entry.Excluded = append(entry.Excluded, s)
					resolved := resolveCatalogPath(folderPath, s)
					if resolved != "" {
						entry.ExcludedPathKeys[PathKey(resolved)] = struct{}{}
					}
				}
			}
		}
	}

	for _, slot := range primarySlotKeys {
		if rawVal, ok := raw[slot].(string); ok && strings.TrimSpace(rawVal) != "" {
			resolved := resolveCatalogPath(folderPath, rawVal)
			if resolved != "" {
				entry.PrimaryBySlot[slot] = resolved
				entry.PrimaryByPathKey[PathKey(resolved)] = slot
			}
		}
	}

	if rawFiles, exists := raw["files"]; exists && rawFiles != nil {
		items, ok := rawFiles.([]any)
		if !ok {
			malformed = true
		} else {
			for _, item := range items {
				m, ok := item.(map[string]any)
				if !ok {
					malformed = true
					continue
				}
				rec, ok := parseCatalogFileRecord(folderPath, m)
				if !ok {
					malformed = true
					continue
				}
				entry.Files = append(entry.Files, rec)
				pk := PathKey(rec.Path)
				// "lab" wins over "generated" if duplicated (matching explicit_catalog_origin).
				if existing, has := entry.OriginByPathKey[pk]; !has || existing != OriginLab {
					entry.OriginByPathKey[pk] = rec.Origin
				}
			}
		}
	}

	entry.Malformed = malformed
	return entry, malformed
}

func parseCatalogFileRecord(folderPath string, m map[string]any) (CatalogFileRecord, bool) {
	rawPath, ok := m["path"].(string)
	if !ok || rawPath == "" || strings.ContainsRune(rawPath, 0) {
		return CatalogFileRecord{}, false
	}
	role, ok := m["role"].(string)
	if !ok {
		return CatalogFileRecord{}, false
	}
	if _, valid := validRoles[role]; !valid {
		return CatalogFileRecord{}, false
	}
	resolved := resolveCatalogPath(folderPath, rawPath)
	if resolved == "" {
		return CatalogFileRecord{}, false
	}
	origin := OriginLab
	if o, ok := m["origin"].(string); ok && o == string(OriginGenerated) {
		origin = OriginGenerated
	}
	rec := CatalogFileRecord{
		Path:   resolved,
		Role:   role,
		Origin: origin,
	}
	if v, ok := toInt64(m["size"]); ok {
		rec.Size = &v
	}
	if v, ok := toInt64(m["mtime"]); ok {
		rec.Mtime = &v
	}
	if v, ok := m["added"].(string); ok {
		rec.Added = v
	}
	if v, ok := m["user"].(bool); ok {
		rec.User = v
	}
	if v, ok := m["archive"].(bool); ok {
		rec.Archive = v
	}
	if v, ok := m["hidden"].(bool); ok {
		rec.Hidden = v
	}
	if stats, ok := m["stats"].(map[string]any); ok {
		rec.Stats = stats
	}
	return rec, true
}

func resolveCatalogPath(folderPath, raw string) string {
	if raw == "" || strings.ContainsRune(raw, 0) || IsNetworkPath(raw) {
		return ""
	}
	if strings.HasPrefix(raw, "~/") || raw == "~" {
		if home, err := os.UserHomeDir(); err == nil && home != "" {
			if raw == "~" {
				raw = home
			} else {
				raw = filepath.Join(home, raw[2:])
			}
		}
	}
	if filepath.IsAbs(raw) {
		return filepath.Clean(raw)
	}
	return filepath.Clean(filepath.Join(folderPath, filepath.FromSlash(raw)))
}

// ReadSampleWorkspaceConfined reads and validates wgsextract.sample.toml from dirFD
// without following symlinks, without hydrating cloud placeholders, and handling invalid UTF-8 cleanly (#2665).
func ReadSampleWorkspaceConfined(
	ctx context.Context,
	dirFD *os.File,
	folderPath string,
	hasGenomeConfig bool,
	inMyGenomesRoot bool,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*SampleWorkspace, *FileStamp) {
	data, stamp, onlineOnly, exists, err := readConfinedChildBytes(
		ctx, dirFD, folderPath, WorkspaceFileName, MaxWorkspaceBytes, isOnlineOnly,
	)
	if !exists && err == nil {
		return nil, nil
	}
	stCopy := stamp
	isGenomeFolder := hasGenomeConfig || inMyGenomesRoot
	if onlineOnly {
		return &SampleWorkspace{
			Folder:         folderPath,
			IsGenomeFolder: isGenomeFolder,
			OnlineOnly:     true,
			Problem:        "online-only cloud file",
		}, &stCopy
	}
	if err != nil {
		return &SampleWorkspace{
			Folder:         folderPath,
			IsGenomeFolder: isGenomeFolder,
			Problem:        err.Error(),
		}, &stCopy
	}
	// Reject invalid UTF-8 cleanly (#2665).
	if !utf8.Valid(data) {
		return &SampleWorkspace{
			Folder:         folderPath,
			IsGenomeFolder: isGenomeFolder,
			Problem:        "not valid UTF-8",
		}, &stCopy
	}
	var raw map[string]any
	if err := toml.Unmarshal(data, &raw); err != nil {
		return &SampleWorkspace{
			Folder:         folderPath,
			IsGenomeFolder: isGenomeFolder,
			Problem:        "not valid TOML",
		}, &stCopy
	}
	return parseSampleWorkspaceMap(folderPath, isGenomeFolder, raw), &stCopy
}

func parseSampleWorkspaceMap(folderPath string, isGenomeFolder bool, raw map[string]any) *SampleWorkspace {
	ws := &SampleWorkspace{
		Folder:         folderPath,
		IsGenomeFolder: isGenomeFolder,
		FolderOverride: make(map[string]string),
		FileOverrides:  make(map[string]fileOverrideEntry),
		Detected:       make(map[string]detectedFileEntry),
	}
	if raw == nil {
		return ws
	}

	schemaVal, hasSchema := raw["schema"]
	dropDetected := false
	if hasSchema {
		schemaStr, ok := schemaVal.(string)
		if !ok {
			ws.Problem = "unknown schema"
			return ws
		}
		if schemaStr != WorkspaceSchemaID {
			if strings.HasPrefix(schemaStr, WorkspaceSchemaPref) {
				verStr := strings.TrimPrefix(schemaStr, WorkspaceSchemaPref)
				ver, err := strconv.Atoi(verStr)
				if err != nil {
					ws.Problem = "unknown schema"
					return ws
				}
				if ver > WorkspaceSchemaVer {
					ws.Problem = "written by a newer wgsextract"
					return ws
				}
				dropDetected = true
			} else {
				ws.Problem = "unknown schema"
				return ws
			}
		}
	} else {
		dropDetected = true
	}

	// Validate sections matching _malformed() in sample_workspace_format.py.
	for _, sec := range []string{"override", "detected", "outputs"} {
		val, ok := raw[sec]
		if !ok || val == nil {
			continue
		}
		tbl, ok := val.(map[string]any)
		if !ok {
			ws.Problem = fmt.Sprintf("[%s] is not a table", sec)
			return ws
		}
		if sec == "override" {
			for _, v := range tbl {
				if _, isStr := v.(string); isStr {
					continue
				}
				sub, isMap := v.(map[string]any)
				if !isMap {
					ws.Problem = "malformed [override] entry"
					return ws
				}
				if _, hasFP := sub["fingerprint"]; !hasFP {
					ws.Problem = "malformed [override] entry"
					return ws
				}
			}
		} else {
			for _, v := range tbl {
				if _, isMap := v.(map[string]any); !isMap {
					ws.Problem = fmt.Sprintf("malformed [%s] entry", sec)
					return ws
				}
			}
		}
	}

	ws.Valid = true

	// Parse [override].
	if ov, ok := raw["override"].(map[string]any); ok {
		for k, v := range ov {
			if strVal, isStr := v.(string); isStr {
				// Folder-wide overrides apply only to person facts (sex) in a genome folder.
				if k == "sex" && isGenomeFolder {
					if norm, ok := normalizeSexOverride(strVal); ok {
						ws.FolderOverride["sex"] = norm
					}
				}
				continue
			}
			if sub, isMap := v.(map[string]any); isMap {
				fp, _ := sub["fingerprint"].(string)
				vals := make(map[string]string)
				for fk, fv := range sub {
					if fk == "fingerprint" {
						continue
					}
					if fk == "sex" {
						if s, ok := fv.(string); ok {
							if norm, ok := normalizeSexOverride(s); ok {
								vals["sex"] = norm
							}
						}
					}
				}
				ws.FileOverrides[k] = fileOverrideEntry{Fingerprint: fp, Values: vals}
			}
		}
	}

	// Parse [detected].
	if !dropDetected {
		if det, ok := raw["detected"].(map[string]any); ok {
			for fileKey, v := range det {
				entryMap, ok := v.(map[string]any)
				if !ok {
					continue
				}
				fp, _ := entryMap["fingerprint"].(string)
				facts := make(map[string]recordedFact)
				for factName, fv := range entryMap {
					if factName == "fingerprint" {
						continue
					}
					fm, ok := fv.(map[string]any)
					if !ok {
						continue
					}
					val, hasVal := fm["value"]
					if !hasVal {
						continue
					}
					rf := recordedFact{Value: val}
					if m, ok := fm["method"].(string); ok {
						rf.Method = m
					}
					if c, ok := fm["confidence"].(string); ok {
						rf.Confidence = c
					}
					if ver, ok := toInt64(fm["version"]); ok {
						rf.Version = int(ver)
						rf.HasVersion = true
					}
					facts[factName] = rf
				}
				ws.Detected[fileKey] = detectedFileEntry{Fingerprint: fp, Facts: facts}
			}
		}
	}

	return ws
}

func normalizeSexOverride(raw string) (string, bool) {
	trimmed := strings.TrimSpace(raw)
	if norm, ok := sexAliases[strings.ToLower(trimmed)]; ok {
		return norm, true
	}
	return "", false
}

// WorkspaceKey matches SampleWorkspace.key() in core/sample_workspace.py.
func (ws *SampleWorkspace) WorkspaceKey(filePath string) string {
	rel, err := filepath.Rel(ws.Folder, filePath)
	if err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return filepath.ToSlash(rel)
	}
	return filePath
}

// HasFileEntries reports whether the workspace has any per-file overrides or detected facts for key.
func (ws *SampleWorkspace) HasFileEntries(key string) bool {
	if ws == nil || !ws.Valid {
		return false
	}
	if _, ok := ws.FileOverrides[key]; ok {
		return true
	}
	if _, ok := ws.Detected[key]; ok {
		return true
	}
	return false
}

// ApplyFacts enriches file with build, depth, sex, sex_evidence, and observed_sex from ws,
// matching _add_facts() in src/wgsextract_cli/server/library.py.
// getFingerprint is called lazily ONLY when ws actually has a per-file entry matching file's key.
func (ws *SampleWorkspace) ApplyFacts(file *LibraryFile, filePath string, getFingerprint func() string) {
	if ws == nil || !ws.Valid || file == nil {
		return
	}
	key := ws.WorkspaceKey(filePath)
	var fp string
	fpComputed := false
	resolveFP := func() string {
		if !fpComputed {
			fpComputed = true
			if getFingerprint != nil {
				fp = getFingerprint()
			}
		}
		return fp
	}

	// Detected helper checking version + fingerprint match.
	getDetected := func(name string, requiredVersion int) (recordedFact, bool) {
		det, ok := ws.Detected[key]
		if !ok || det.Fingerprint == "" {
			return recordedFact{}, false
		}
		rf, ok := det.Facts[name]
		if !ok || !rf.HasVersion || rf.Version != requiredVersion {
			return recordedFact{}, false
		}
		if cur := resolveFP(); cur == "" || cur != det.Fingerprint {
			return recordedFact{}, false
		}
		return rf, true
	}

	// 1. Build (detected only; build is not overridable).
	if rf, ok := getDetected("build", buildDetectorVer); ok {
		if s, ok := rf.Value.(string); ok && s != "" {
			file.Build = s
		}
	}

	// 2. Mean coverage -> depth & depth_estimated.
	if rf, ok := getDetected("mean_coverage", coverageDetectorVer); ok {
		if v, ok := toFloat64(rf.Value); ok && !math.IsNaN(v) && !math.IsInf(v, 0) && v >= 0 {
			file.Depth = &v
			if rf.Method == depthSampledMethod {
				file.DepthEstimated = true
			}
		}
	}

	// 3. Sex (file override > folder override > detected) + observed_sex.
	var sexOverride string
	if fov, ok := ws.FileOverrides[key]; ok && fov.Fingerprint != "" {
		if v, has := fov.Values["sex"]; has {
			if cur := resolveFP(); cur != "" && cur == fov.Fingerprint {
				sexOverride = v
			}
		}
	}
	if sexOverride == "" {
		if v, has := ws.FolderOverride["sex"]; has {
			sexOverride = v
		}
	}

	detSex, hasDetSex := getDetected("sex", sexDetectorVersion)
	if hasDetSex {
		if s, ok := detSex.Value.(string); ok && s != "" {
			file.ObservedSex = factToSexEvidence(s, detSex.Method, detSex.Confidence, false)
		}
	}

	if sexOverride != "" {
		file.Sex = sexOverride
		file.SexEvidence = factToSexEvidence(sexOverride, "declared", "low", true)
	} else if hasDetSex {
		if s, ok := detSex.Value.(string); ok && s != "" {
			file.Sex = s
			file.SexEvidence = factToSexEvidence(s, detSex.Method, detSex.Confidence, false)
		}
	}
}

func factToSexEvidence(val, method, confidence string, declared bool) *LibrarySex {
	conf := "low"
	switch confidence {
	case "high", "medium":
		conf = confidence
	}
	if method == "" {
		if declared {
			method = "declared"
		} else {
			method = "recorded evidence"
		}
	}
	return &LibrarySex{
		Value:      val,
		Method:     method,
		Confidence: conf,
		Declared:   declared,
	}
}

// ComputeFingerprint computes the wgse-fp1 sampled content fingerprint through an open
// confined directory handle without following symlinks and without materializing dataless files,
// matching core/result_files.py:fingerprint().
func ComputeFingerprint(parentFD *os.File, name string) (string, error) {
	var out string
	err := dataless.WithoutMaterialization(func() error {
		f, oerr := confined.OpenChildFileNoFollow(parentFD, name, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		meta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !meta.IsRegular {
			return confined.ErrNotRegular
		}
		if meta.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		size := meta.Size
		h := sha256.New()
		h.Write([]byte("wgse-fp1\x00"))
		h.Write([]byte(strconv.FormatInt(size, 10)))
		h.Write([]byte{0})

		if size <= fullFingerprintMax {
			if _, cerr := io.Copy(h, io.LimitReader(f, fullFingerprintMax+1)); cerr != nil {
				return cerr
			}
		} else {
			buf := make([]byte, fingerprintBlock)
			offsets := [3]int64{
				0,
				(size - fingerprintBlock) / 2,
				size - fingerprintBlock,
			}
			for _, off := range offsets {
				if _, serr := f.Seek(off, io.SeekStart); serr != nil {
					return serr
				}
				n, rerr := io.ReadFull(f, buf)
				if rerr != nil && !errors.Is(rerr, io.EOF) && !errors.Is(rerr, io.ErrUnexpectedEOF) {
					return rerr
				}
				h.Write(buf[:n])
			}
		}
		out = fingerprintPrefix + hex.EncodeToString(h.Sum(nil))
		return nil
	})
	if err != nil {
		return "", err
	}
	return out, nil
}

// IsGeneratedPath matches core/mygenomes/files.py:generated_origin().
func IsGeneratedPath(filePath string) bool {
	base := filepath.Base(filePath)
	if generatedNameRe.MatchString(base) {
		return true
	}
	dir := filepath.Dir(filePath)
	for dir != "" && dir != "." && dir != string(filepath.Separator) {
		part := filepath.Base(dir)
		if generatedDirRe.MatchString(part) {
			return true
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	return false
}

// EffectiveOrigin computes whether a file is "lab" or "generated".
func EffectiveOrigin(
	fileID, filePath string,
	registryOrigins map[string]Origin,
	overlays []*MyGenomesEntry,
) Origin {
	return EffectiveOriginWithIdentity(fileID, filePath, FileIdentity{}, registryOrigins, overlays, nil)
}

// EffectiveOriginWithIdentity computes whether a file is "lab" or "generated" using both
// exact PathKey lookup and verified filesystem identity so case-insensitive
// macOS spelling differences or hardlinks never defeat lab protection. "generated" makes a
// file deletable, so another name passes it on only if the complete file IDs match.
func EffectiveOriginWithIdentity(
	fileID, filePath string,
	id FileIdentity,
	registryOrigins map[string]Origin,
	overlays []*MyGenomesEntry,
	prot *catalogProtectionIndex,
) Origin {
	key := PathKey(filePath)

	// 1. Explicit [[files]] origin across all catalogs; "lab" wins fail-closed.
	foundGenerated := false
	for _, ov := range overlays {
		if ov == nil {
			continue
		}
		if o, ok := ov.OriginByPathKey[key]; ok {
			if o == OriginLab {
				return OriginLab
			}
			if o == OriginGenerated {
				foundGenerated = true
			}
		}
	}
	if prot != nil {
		if id.Valid() {
			if _, lab := prot.labIdentities[id.partial()]; lab {
				return OriginLab
			}
		}
		if full, ok := id.complete(); ok {
			if _, generated := prot.generatedIdentities[full]; generated {
				foundGenerated = true
			}
		}
		if _, ambiguous := prot.ambiguousLabFoldKeys[strings.ToLower(filepath.Clean(filePath))]; ambiguous {
			return OriginLab
		}
	}
	if foundGenerated {
		return OriginGenerated
	}

	// 2. Registry origin override.
	if o, ok := registryOrigins[fileID]; ok && (o == OriginLab || o == OriginGenerated) {
		return o
	}

	// 3. Excluded from any catalog -> lab.
	for _, ov := range overlays {
		if ov == nil {
			continue
		}
		if _, excluded := ov.ExcludedPathKeys[key]; excluded {
			return OriginLab
		}
	}
	if prot != nil && id.Valid() {
		if _, excluded := prot.excludedIdentities[id.partial()]; excluded {
			return OriginLab
		}
	}

	// 4. Nearest enclosing catalog folder.
	var enclosing *MyGenomesEntry
	enclosingDepth := -1
	for _, ov := range overlays {
		if ov == nil || ov.Folder == "" {
			continue
		}
		if isPathWithinRoot(filePath, ov.Folder) {
			d := len(strings.Split(filepath.Clean(ov.Folder), string(filepath.Separator)))
			if d > enclosingDepth {
				enclosingDepth = d
				enclosing = ov
			}
		}
	}
	if enclosing != nil {
		if enclosing.Created != "" || IsGeneratedPath(filePath) {
			return OriginGenerated
		}
		return OriginLab
	}

	if IsGeneratedPath(filePath) {
		return OriginGenerated
	}
	return OriginLab
}

const browseSampleBytes int64 = 4096

// ComputeBrowseFingerprint computes the assignment/selection fingerprint through an open
// confined directory handle without following symlinks and without materializing dataless files,
// matching library_browse.py:_fingerprint() (_SAMPLE = 4096).
func ComputeBrowseFingerprint(parentFD *os.File, name string) (string, FileStamp, error) {
	return computeBrowseFingerprintWithBuffer(parentFD, name, nil)
}

// A nonempty buffer must hold browseSampleBytes and may be reused only between sequential reads.
func computeBrowseFingerprintWithBuffer(parentFD *os.File, name string, buf []byte) (string, FileStamp, error) {
	var out string
	var stamp FileStamp
	err := dataless.WithoutMaterialization(func() error {
		f, oerr := confined.OpenChildFileNoFollow(parentFD, name, false)
		if oerr != nil {
			return oerr
		}
		defer f.Close()
		beforeMeta, merr := confined.FileHandleMeta(f)
		if merr != nil {
			return merr
		}
		if !beforeMeta.IsRegular {
			return confined.ErrNotRegular
		}
		if beforeMeta.IsOnlineOnly {
			return confined.ErrOnlineOnly
		}
		size := beforeMeta.Size
		if len(buf) == 0 {
			buf = make([]byte, browseSampleBytes)
		}
		h := sha256.New()
		fmt.Fprintf(h, "%d:%d:", size, beforeMeta.MtimeNs)
		if size <= 3*browseSampleBytes {
			if _, cerr := io.CopyBuffer(h, io.LimitReader(f, 3*browseSampleBytes), buf); cerr != nil {
				return cerr
			}
		} else {
			buf = buf[:browseSampleBytes]
			offsets := [3]int64{
				0,
				(size - browseSampleBytes) / 2,
				size - browseSampleBytes,
			}
			for _, off := range offsets {
				if _, serr := f.Seek(off, io.SeekStart); serr != nil {
					return serr
				}
				n, rerr := io.ReadFull(f, buf)
				if rerr != nil && !errors.Is(rerr, io.EOF) && !errors.Is(rerr, io.ErrUnexpectedEOF) {
					return rerr
				}
				h.Write(buf[:n])
			}
		}
		afterMeta, aerr := confined.FileHandleMeta(f)
		if aerr != nil {
			return aerr
		}
		beforeStamp := stampFromMeta(beforeMeta)
		afterStamp := stampFromMeta(afterMeta)
		if beforeStamp != afterStamp {
			return os.ErrInvalid
		}
		stamp = afterStamp
		out = hex.EncodeToString(h.Sum(nil))
		return nil
	})
	if err != nil {
		if isDatalessReadRefused(err) {
			return "", FileStamp{}, confined.ErrOnlineOnly
		}
		return "", FileStamp{}, err
	}
	return out, stamp, nil
}

// ComputeFileVersion hashes the browsed file's path, stamp and fingerprint.
func ComputeFileVersion(fullPath string, stamp FileStamp, browseFingerprint string) string {
	t, ok := stamp.versionIdentityTuple()
	if !ok {
		return ""
	}
	h := sha256.New()
	h.Write([]byte(fullPath))
	fmt.Fprintf(h, ":(%s, %s, %s, %s, %s):%s", t[0], t[1], t[2], t[3], t[4], browseFingerprint)
	return hex.EncodeToString(h.Sum(nil))
}

// ReadRegistryFile reads an optional library.json file safely without following symlinks
// and without calling EvalSymlinks on the configured registry parent path.
// It distinguishes an absent registry from an online-only or unreadable policy so callers
// can fail closed for remote publication.
func ReadRegistryFile(ctx context.Context, registryPath string, isOnlineOnly func(context.Context, string) (bool, error)) RegistryReadResult {
	trimmed := strings.TrimSpace(registryPath)
	if trimmed == "" {
		return RegistryReadResult{Status: RegistryAbsent}
	}
	if IsNetworkPath(trimmed) {
		return RegistryReadResult{Status: RegistryUnreadable, Err: confined.ErrOutsideRoot}
	}
	abs, err := filepath.Abs(trimmed)
	if err != nil {
		return RegistryReadResult{Status: RegistryUnreadable, Err: err}
	}
	abs = filepath.Clean(abs)
	parentDir := filepath.Dir(abs)
	baseName := filepath.Base(abs)

	var res RegistryReadResult
	err = dataless.WithoutMaterialization(func() error {
		dirFD, derr := confined.OpenDirNoFollow(parentDir)
		if derr != nil {
			if errors.Is(derr, os.ErrNotExist) {
				res = RegistryReadResult{Status: RegistryAbsent}
			} else {
				res = RegistryReadResult{Status: RegistryUnreadable, Err: derr}
			}
			return nil
		}
		defer dirFD.Close()

		data, stamp, onlineOnly, exists, rerr := readConfinedChildBytes(
			ctx, dirFD, parentDir, baseName, MaxRegistryBytes, isOnlineOnly,
		)
		if !exists && rerr == nil {
			res = RegistryReadResult{Status: RegistryAbsent}
			return nil
		}
		stCopy := stamp
		if onlineOnly {
			res = RegistryReadResult{Status: RegistryOnlineOnly, Stamp: &stCopy, Err: confined.ErrOnlineOnly}
			return nil
		}
		if rerr != nil {
			res = RegistryReadResult{Status: RegistryUnreadable, Stamp: &stCopy, Err: rerr}
			return nil
		}
		if !utf8.Valid(data) {
			res = RegistryReadResult{Status: RegistryUnreadable, Stamp: &stCopy, Err: errors.New("registry is not valid UTF-8")}
			return nil
		}
		var reg RegistryFile
		if jerr := json.Unmarshal(data, &reg); jerr != nil {
			res = RegistryReadResult{Status: RegistryUnreadable, Stamp: &stCopy, Err: jerr}
			return nil
		}
		if reg.Assignments == nil {
			reg.Assignments = map[string]RegistryAssignment{}
		}
		if reg.People == nil {
			reg.People = map[string]RegistryPerson{}
		}
		if reg.Visibility == nil {
			reg.Visibility = map[string]RegistryVisEntry{}
		}
		if reg.Origins == nil {
			reg.Origins = map[string]Origin{}
		}
		res = RegistryReadResult{Status: RegistryOK, File: &reg, Stamp: &stCopy}
		return nil
	})
	if err != nil {
		return RegistryReadResult{Status: RegistryUnreadable, Err: err}
	}
	return res
}

func toInt64(v any) (int64, bool) {
	switch n := v.(type) {
	case int64:
		return n, true
	case int:
		return int64(n), true
	case uint64:
		if n <= math.MaxInt64 {
			return int64(n), true
		}
	case float64:
		if !math.IsNaN(n) && !math.IsInf(n, 0) && math.Trunc(n) == n && n >= -0x1p63 && n < 0x1p63 {
			return int64(n), true
		}
	}
	return 0, false
}

func toFloat64(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int64:
		return float64(n), true
	case int:
		return float64(n), true
	case uint64:
		return float64(n), true
	}
	return 0, false
}

// ToDocument serializes MyGenomesEntry into a TOML-ready map matching Entry.to_document().
func (e *MyGenomesEntry) ToDocument() map[string]any {
	doc := make(map[string]any)
	for k, v := range e.Raw {
		if k == "entry" || k == "files" {
			continue
		}
		if _, isSlot := primarySlotSet[k]; isSlot {
			if value, ok := v.(string); ok && isReadSlot(k) && e.PrimaryBySlot[k] == "" && value != "" && resolveCatalogPath(e.Folder, value) == "" {
				doc[k] = value
			}
			continue
		}
		doc[k] = v
	}
	for _, slot := range primarySlotKeys {
		if target, ok := e.PrimaryBySlot[slot]; ok && target != "" {
			doc[slot] = catalogDisplayPath(e.Folder, target)
		}
	}
	kind := e.Kind
	if kind != "genome" && kind != "microarray" {
		kind = "genome"
	}
	entryTbl := map[string]any{
		"name": e.Name,
		"kind": kind,
	}
	if e.SampleID != "" {
		entryTbl["sample_id"] = e.SampleID
	}
	if e.FirstTested != "" {
		entryTbl["first_tested"] = e.FirstTested
	}
	if e.Created != "" {
		entryTbl["created"] = e.Created
	}
	if e.Note != "" {
		entryTbl["note"] = e.Note
	}
	if e.Relationship != "" {
		entryTbl["relationship"] = e.Relationship
	}
	if e.Removed {
		entryTbl["removed"] = true
	}
	if e.Raw != nil {
		if rawEntry, ok := e.Raw["entry"].(map[string]any); ok {
			if lid, ok := rawEntry["legacy_person_id"].(string); ok && lid != "" {
				entryTbl["legacy_person_id"] = lid
			}
		}
	}
	if len(e.Excluded) > 0 {
		seen := make(map[string]struct{}, len(e.Excluded))
		sorted := make([]string, 0, len(e.Excluded))
		for _, ex := range e.Excluded {
			if ex == "" {
				continue
			}
			if _, dup := seen[ex]; dup {
				continue
			}
			seen[ex] = struct{}{}
			sorted = append(sorted, ex)
		}
		if len(sorted) > 0 {
			sortStrings(sorted)
			entryTbl["excluded"] = sorted
		}
	}
	doc["entry"] = entryTbl

	if len(e.Files) > 0 {
		files := make([]map[string]any, 0, len(e.Files))
		for _, f := range e.Files {
			tbl := map[string]any{
				"path":   catalogDisplayPath(e.Folder, f.Path),
				"role":   f.Role,
				"origin": string(f.Origin),
			}
			if f.Size != nil {
				tbl["size"] = *f.Size
			}
			if f.Mtime != nil {
				tbl["mtime"] = *f.Mtime
			}
			if f.Added != "" {
				tbl["added"] = f.Added
			}
			if f.User {
				tbl["user"] = true
			}
			if f.Archive {
				tbl["archive"] = true
			}
			if f.Hidden {
				tbl["hidden"] = true
			}
			if len(f.Stats) > 0 {
				tbl["stats"] = f.Stats
			}
			files = append(files, tbl)
		}
		doc["files"] = files
	}
	return doc
}

var primarySlotSet = map[string]struct{}{
	"alignment": {},
	"vcf":       {},
	"fastq_r1":  {},
	"fastq_r2":  {},
}

func sortStrings(s []string) {
	for i := 1; i < len(s); i++ {
		key := s[i]
		j := i - 1
		for j >= 0 && s[j] > key {
			s[j+1] = s[j]
			j--
		}
		s[j+1] = key
	}
}

func catalogDisplayPath(folder, target string) string {
	cleanFolder := filepath.Clean(folder)
	cleanTarget := filepath.Clean(target)
	if isPathWithinRoot(cleanTarget, cleanFolder) && cleanTarget != cleanFolder {
		if rel, err := filepath.Rel(cleanFolder, cleanTarget); err == nil && rel != "" && rel != "." && !strings.HasPrefix(rel, "..") {
			return filepath.ToSlash(rel)
		}
	}
	return filepath.ToSlash(cleanTarget)
}

func mapConfinedLockError(targetDesc string, err error) error {
	if err == nil {
		return nil
	}
	if _, ok := AsAPIError(err); ok {
		return err
	}
	if errors.Is(err, confined.ErrSymlink) || errors.Is(err, confined.ErrNotRegular) {
		return errPathNotAllowed(fmt.Sprintf("Refusing to lock %s through a symbolic link or non-regular file.", targetDesc))
	}
	if errors.Is(err, confined.ErrOnlineOnly) {
		return errOnlineOnly(fmt.Sprintf("Lock for %s is online-only; make it available offline first.", targetDesc))
	}
	if errors.Is(err, confined.ErrTooLarge) {
		return errConflict(fmt.Sprintf("Lock file for %s is malformed.", targetDesc))
	}
	return err
}

func catalogPayload(entry *MyGenomesEntry) ([]byte, error) {
	if entry == nil || entry.Folder == "" {
		return nil, errPathNotAllowed("Invalid My Genomes folder.")
	}
	if entry.ConfigOnlineOnly {
		return nil, errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
	}
	if entry.Malformed {
		return nil, errConflict(fmt.Sprintf("This person's %s is unreadable; fix it before updating it.", GenomeConfigFileName))
	}
	data, err := toml.Marshal(entry.ToDocument())
	if err != nil {
		return nil, errCatalogSaveFailed(entry.Folder, err)
	}
	if len(data) == 0 || data[len(data)-1] != '\n' {
		data = append(data, '\n')
	}
	if int64(len(data)) > MaxCatalogBytes {
		return nil, errEditLimit()
	}

	return data, nil
}

// WriteGenomeConfigConfined atomically writes genome-config.toml (mode 0600, fsync + rename)
// under a confined no-follow directory handle and handle-relative lock, refusing symlinks,
// non-regular files, online-only placeholders, malformed catalogs, oversized outputs, and
// concurrent modifications (returning 409 library_changed on stamp mismatch).
func WriteGenomeConfigConfined(
	ctx context.Context,
	entry *MyGenomesEntry,
	isOnlineOnly func(context.Context, string) (bool, error),
) error {
	return removalLocks(nil).writeGenomeConfigConfined(ctx, entry, isOnlineOnly, nil)
}

func (locks removalLocks) writeGenomeConfigConfined(
	ctx context.Context,
	entry *MyGenomesEntry,
	isOnlineOnly func(context.Context, string) (bool, error),
	undo *catalogWrite,
) error {
	data, err := catalogPayload(entry)
	if err != nil {
		return err
	}
	return locks.replaceGenomeConfigConfined(ctx, entry, isOnlineOnly, data, undo)
}

// A nil replacement removes a catalog created by the failed edit. Even a
// removal must pass the same lock, local-file and stamp checks as a save.
func (locks removalLocks) replaceGenomeConfigConfined(
	ctx context.Context,
	entry *MyGenomesEntry,
	isOnlineOnly func(context.Context, string) (bool, error),
	data []byte,
	undo *catalogWrite,
) error {
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}
	cfgPath := filepath.Join(entry.Folder, GenomeConfigFileName)
	// Open the parent directory handle no-follow BEFORE touching any lock file so a symlinked
	// folder can never create or reclaim lock files outside the intended directory.
	dirFD, derr := confined.OpenDirNoFollow(entry.Folder)
	if derr != nil {
		if errors.Is(derr, confined.ErrSymlink) {
			return errPathNotAllowed("Refusing to write a My Genomes catalog through a symbolic link or non-regular file.")
		}
		return errCatalogSaveFailed(entry.Folder, derr)
	}
	defer dirFD.Close()

	// Pre-check target before acquiring the lock so a symlinked catalog creates no lock file.
	if meta, serr := confined.StatChildNoFollow(dirFD, GenomeConfigFileName); serr == nil {
		if meta.IsSymlink || !meta.IsRegular {
			return errPathNotAllowed("Refusing to write a My Genomes catalog through a symbolic link or non-regular file.")
		}
		if meta.IsOnlineOnly {
			return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
		}
		if online, oerr := isOnlineOnly(ctx, cfgPath); oerr != nil || online {
			return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
		}
	} else if !errors.Is(serr, os.ErrNotExist) {
		return errCatalogSaveFailed(entry.Folder, serr)
	}

	lockErr := locks.withFileLock(ctx, dirFD, GenomeConfigFileName, isOnlineOnly, func() error {
		// Re-check target type, cloud status, and loaded stamp under the shared lock.
		if meta, serr := confined.StatChildNoFollow(dirFD, GenomeConfigFileName); serr == nil {
			if meta.IsSymlink || !meta.IsRegular {
				return errPathNotAllowed("Refusing to write a My Genomes catalog through a symbolic link or non-regular file.")
			}
			if meta.IsOnlineOnly {
				return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
			}
			if online, oerr := isOnlineOnly(ctx, cfgPath); oerr != nil || online {
				return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
			}
			// The cloud probe can block. Check the full kernel stamp again before
			// replacing or unlinking, including Windows ChangeTime and file ID.
			current, err := confined.StatChildNoFollow(dirFD, GenomeConfigFileName)
			if err != nil || entry.ConfigStamp == nil || !current.SameObject(entry.ConfigStamp.metaIdentity()) || stampFromMeta(current) != *entry.ConfigStamp {
				return errLibraryChanged("")
			}
		} else if errors.Is(serr, os.ErrNotExist) {
			if entry.ConfigStamp != nil {
				return errLibraryChanged("")
			}
		} else {
			return errCatalogSaveFailed(entry.Folder, serr)
		}

		if undo != nil && entry.ConfigStamp != nil {
			// Preserve comments and unknown fields, not a reserialization of the parsed entry.
			previous, stamp, online, exists, err := readConfinedChildBytes(ctx, dirFD, entry.Folder, GenomeConfigFileName, MaxCatalogBytes, isOnlineOnly)
			if err != nil {
				return errCatalogSaveFailed(entry.Folder, err)
			}
			if online {
				return errOnlineOnly(fmt.Sprintf("%s is online-only; make it available offline first.", cfgPath))
			}
			if !exists || stamp != *entry.ConfigStamp {
				return errLibraryChanged("")
			}
			undo.previous = previous
		}
		if data == nil {
			return confined.UnlinkChildIfNoFollow(dirFD, GenomeConfigFileName, func(meta confined.FileMeta) error {
				if !meta.IsRegular || meta.IsSymlink || meta.IsOnlineOnly || entry.ConfigStamp == nil || !meta.SameObject(entry.ConfigStamp.metaIdentity()) || stampFromMeta(meta) != *entry.ConfigStamp {
					return errLibraryChanged("")
				}
				return nil
			})
		}
		if werr := confined.WriteFileAtomicInDir(dirFD, GenomeConfigFileName, data, 0o600); werr != nil {
			if errors.Is(werr, confined.ErrSymlink) || errors.Is(werr, confined.ErrNotRegular) {
				return errPathNotAllowed("Refusing to write a My Genomes catalog through a symbolic link or non-regular file.")
			}
			if errors.Is(werr, confined.ErrOnlineOnly) {
				return errOnlineOnly(fmt.Sprintf("%s in %s is online-only; make it available offline before updating it.", GenomeConfigFileName, entry.Folder))
			}
			return errCatalogSaveFailed(entry.Folder, werr)
		}
		entry.ConfigStamp = nil
		if newMeta, serr := confined.StatChildNoFollow(dirFD, GenomeConfigFileName); serr == nil && newMeta.IsRegular && !newMeta.IsSymlink {
			st := stampFromMeta(newMeta)
			entry.ConfigStamp = &st
		}
		return nil
	})
	if lockErr != nil {
		mapped := mapConfinedLockError(GenomeConfigFileName, lockErr)
		if _, ok := AsAPIError(mapped); ok {
			return mapped
		}
		return errCatalogSaveFailed(entry.Folder, mapped)
	}
	return nil
}

func registryPayload(reg *RegistryFile) ([]byte, error) {
	if reg.Assignments == nil {
		reg.Assignments = map[string]RegistryAssignment{}
	}
	if reg.People == nil {
		reg.People = map[string]RegistryPerson{}
	}
	if reg.Visibility == nil {
		reg.Visibility = map[string]RegistryVisEntry{}
	}

	body := map[string]any{
		"revision":     reg.Revision,
		"assignments":  reg.Assignments,
		"people":       reg.People,
		"visibility":   reg.Visibility,
		"registration": reg.Registration,
	}
	if len(reg.Origins) > 0 {
		body["origins"] = reg.Origins
	}
	payload, err := json.Marshal(body)
	if err != nil {
		return nil, errRegistrySaveFailed(err)
	}
	payload = append(payload, '\n')
	restoreReserve := 0
	for _, v := range reg.Visibility {
		if v.Hidden {
			restoreReserve++
		}
	}
	if int64(len(payload)+restoreReserve) > MaxRegistryBytes {
		return nil, errEditLimit()
	}

	return payload, nil
}

// WriteRegistryFileConfined atomically writes library.json (mode 0600, fsync + rename)
// under a confined no-follow parent directory handle and handle-relative lock, verifying
// the loaded stamp and revision under lock so concurrent updates cannot be silently lost.
func WriteRegistryFileConfined(
	ctx context.Context,
	registryPath string,
	reg *RegistryFile,
	expectedStamp *FileStamp,
	expectedRevision string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*FileStamp, error) {
	return removalLocks(nil).writeRegistryFileConfined(ctx, registryPath, reg, expectedStamp, expectedRevision, isOnlineOnly)
}

func (locks removalLocks) writeRegistryFileConfined(
	ctx context.Context,
	registryPath string,
	reg *RegistryFile,
	expectedStamp *FileStamp,
	expectedRevision string,
	isOnlineOnly func(context.Context, string) (bool, error),
) (*FileStamp, error) {
	trimmed := strings.TrimSpace(registryPath)
	if trimmed == "" {
		return nil, errLibraryReadOnly("Library edits require a configured library state path.")
	}
	if IsNetworkPath(trimmed) || strings.ContainsRune(trimmed, 0) {
		return nil, errPathNotAllowed("Registry path must be a local path.")
	}
	abs, err := filepath.Abs(trimmed)
	if err != nil {
		return nil, errRegistrySaveFailed(err)
	}
	abs = filepath.Clean(abs)
	parentDir := filepath.Dir(abs)
	baseName := filepath.Base(abs)

	payload, err := registryPayload(reg)
	if err != nil {
		return nil, err
	}
	// Ensure parent directory exists, then open handle no-follow BEFORE touching any lock file.
	if err := ensureLocalDirNoFollow(parentDir); err != nil {
		if errors.Is(err, confined.ErrSymlink) {
			return nil, errPathNotAllowed("Refusing to write library registry through a symbolic link.")
		}
		return nil, errRegistrySaveFailed(err)
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	dirFD, derr := confined.OpenDirNoFollow(parentDir)
	if derr != nil {
		if errors.Is(derr, confined.ErrSymlink) {
			return nil, errPathNotAllowed("Refusing to write library registry through a symbolic link.")
		}
		return nil, errRegistrySaveFailed(derr)
	}
	defer dirFD.Close()

	if meta, serr := confined.StatChildNoFollow(dirFD, baseName); serr == nil {
		if meta.IsSymlink || !meta.IsRegular {
			return nil, errPathNotAllowed("Refusing to write library registry through a symbolic link or non-regular file.")
		}
		if meta.IsOnlineOnly {
			return nil, errOnlineOnly("library.json is online-only; make it available offline first.")
		}
		if online, oerr := isOnlineOnly(ctx, abs); oerr != nil || online {
			return nil, errOnlineOnly("library.json is online-only; make it available offline first.")
		}
	} else if !errors.Is(serr, os.ErrNotExist) {
		return nil, errRegistrySaveFailed(serr)
	}

	var savedStamp *FileStamp
	lockErr := locks.withFileLock(ctx, dirFD, baseName, isOnlineOnly, func() error {
		if meta, serr := confined.StatChildNoFollow(dirFD, baseName); serr == nil {
			if meta.IsSymlink || !meta.IsRegular {
				return errPathNotAllowed("Refusing to write library registry through a symbolic link or non-regular file.")
			}
			if meta.IsOnlineOnly {
				return errOnlineOnly("library.json is online-only; make it available offline first.")
			}
			if online, oerr := isOnlineOnly(ctx, abs); oerr != nil || online {
				return errOnlineOnly("library.json is online-only; make it available offline first.")
			}
			if expectedStamp == nil || !stampFromMeta(meta).sameGeneration(*expectedStamp) {
				return errLibraryChanged("")
			}
			// Verify the on-disk revision matches what we scanned, guarding against coarse-mtime collisions.
			curBytes, curStamp, curOnline, curExists, rerr := readConfinedChildBytes(ctx, dirFD, parentDir, baseName, MaxRegistryBytes, isOnlineOnly)
			if curOnline {
				return errOnlineOnly("library.json is online-only; make it available offline first.")
			}
			if rerr != nil || !curExists || !curStamp.sameGeneration(*expectedStamp) || !utf8.Valid(curBytes) {
				return errLibraryChanged("")
			}
			var curReg struct {
				Revision string `json:"revision"`
			}
			if jerr := json.Unmarshal(curBytes, &curReg); jerr != nil || curReg.Revision != expectedRevision {
				return errLibraryChanged("")
			}
		} else if errors.Is(serr, os.ErrNotExist) {
			if expectedStamp != nil {
				return errLibraryChanged("")
			}
		} else {
			return errRegistrySaveFailed(serr)
		}

		if werr := confined.WriteFileAtomicInDir(dirFD, baseName, payload, 0o600); werr != nil {
			if errors.Is(werr, confined.ErrSymlink) || errors.Is(werr, confined.ErrNotRegular) {
				return errPathNotAllowed("Refusing to write library registry through a symbolic link or non-regular file.")
			}
			if errors.Is(werr, confined.ErrOnlineOnly) {
				return errOnlineOnly("library.json is online-only; make it available offline first.")
			}
			return errRegistrySaveFailed(werr)
		}
		if newMeta, serr := confined.StatChildNoFollow(dirFD, baseName); serr == nil && newMeta.IsRegular && !newMeta.IsSymlink {
			st := stampFromMeta(newMeta)
			savedStamp = &st
		}
		return nil
	})
	if lockErr != nil {
		mapped := mapConfinedLockError(baseName, lockErr)
		if _, ok := AsAPIError(mapped); ok {
			return nil, mapped
		}
		return nil, errRegistrySaveFailed(mapped)
	}
	return savedStamp, nil
}

const sampleWorkspaceHeader = "# WGS Extract sample workspace (wgsextract.sample/1); see docs/sample-workspace.md.\n" +
	"# [override] holds your corrections and wins over detection: edit it here\n" +
	"# or with 'wgsextract library facts set'. wgsextract rewrites [detected] and\n" +
	"# [outputs]; comments are not kept.\n\n"

// WriteSampleWorkspaceOverrideConfined updates [override] entries in wgsextract.sample.toml
// atomically (mode 0600, fsync + rename) under a confined no-follow directory handle and
// handle-relative file lock, preserving existing [detected] and [outputs] sections,
// discarding stale per-file override tables on fingerprint mismatch, verifying the loaded
// stamp under lock, and enforcing MaxWorkspaceBytes before replacing the file.
func WriteSampleWorkspaceOverrideConfined(
	ctx context.Context,
	folderPath string,
	filePath string,
	isGenomeFolder bool,
	overrides map[string]string,
	expectedStamp *FileStamp,
	isOnlineOnly func(context.Context, string) (bool, error),
) error {
	if folderPath == "" || filePath == "" {
		return errPathNotAllowed("Invalid workspace folder.")
	}
	if isOnlineOnly == nil {
		isOnlineOnly = dataless.IsOnlineOnlyPath
	}

	dirFD, derr := confined.OpenDirNoFollow(folderPath)
	if derr != nil {
		if errors.Is(derr, confined.ErrSymlink) {
			return errPathNotAllowed("Refusing to write workspace through a symbolic link.")
		}
		return errCatalogSaveFailed(folderPath, derr)
	}
	defer dirFD.Close()

	// Pre-check target before locking so a symlinked workspace creates no lock file.
	if meta, serr := confined.StatChildNoFollow(dirFD, WorkspaceFileName); serr == nil {
		if meta.IsSymlink || !meta.IsRegular {
			return errPathNotAllowed("Refusing to write workspace through a symbolic link or non-regular file.")
		}
		if meta.IsOnlineOnly {
			return errOnlineOnly("wgsextract.sample.toml is online-only; make it available offline first.")
		}
		if online, oerr := isOnlineOnly(ctx, filepath.Join(folderPath, WorkspaceFileName)); oerr != nil || online {
			return errOnlineOnly("wgsextract.sample.toml is online-only; make it available offline first.")
		}
	} else if !errors.Is(serr, os.ErrNotExist) {
		return errCatalogSaveFailed(folderPath, serr)
	}

	lockErr := auth.WithConfinedFileLock(ctx, dirFD, WorkspaceFileName, isOnlineOnly, func() error {
		raw := map[string]any{"schema": WorkspaceSchemaID}
		data, curStamp, onlineOnly, exists, rerr := readConfinedChildBytes(
			ctx, dirFD, folderPath, WorkspaceFileName, MaxWorkspaceBytes, isOnlineOnly,
		)
		if onlineOnly {
			return errOnlineOnly("wgsextract.sample.toml is online-only; make it available offline first.")
		}
		if rerr != nil {
			if errors.Is(rerr, confined.ErrSymlink) || errors.Is(rerr, confined.ErrNotRegular) {
				return errPathNotAllowed("Refusing to write workspace through a symbolic link or non-regular file.")
			}
			return errConflict(fmt.Sprintf("Could not read %s: %v", WorkspaceFileName, rerr))
		}
		if exists {
			if expectedStamp == nil || !curStamp.sameGeneration(*expectedStamp) {
				return errLibraryChanged("")
			}
		} else if expectedStamp != nil {
			return errLibraryChanged("")
		}
		if exists {
			if !utf8.Valid(data) {
				return errConflict("wgsextract.sample.toml is not valid UTF-8.")
			}
			var parsed map[string]any
			if err := toml.Unmarshal(data, &parsed); err != nil {
				return errConflict(fmt.Sprintf("wgsextract.sample.toml is not valid TOML: %v", err))
			}
			if parsed != nil {
				schema, _ := parsed["schema"].(string)
				if schema != "" && schema != WorkspaceSchemaID {
					if strings.HasPrefix(schema, WorkspaceSchemaPref) {
						ver, verr := strconv.Atoi(strings.TrimPrefix(schema, WorkspaceSchemaPref))
						if verr != nil || ver > WorkspaceSchemaVer {
							return errConflict(fmt.Sprintf("wgsextract.sample.toml was written by a newer release (%s).", schema))
						}
					} else {
						return errConflict(fmt.Sprintf("wgsextract.sample.toml has unknown schema %q.", schema))
					}
				}
				if schema != WorkspaceSchemaID {
					delete(parsed, "detected")
					parsed["schema"] = WorkspaceSchemaID
				}
				raw = parsed
			}
		}

		var overrideTbl map[string]any
		if existing, ok := raw["override"]; ok && existing != nil {
			m, ok := existing.(map[string]any)
			if !ok {
				return errConflict("[override] in wgsextract.sample.toml is malformed.")
			}
			overrideTbl = m
		} else {
			overrideTbl = map[string]any{}
		}

		// Compute file fingerprint lazily only when writing a per-file override.
		var fileFP string
		relKey, err := filepath.Rel(folderPath, filePath)
		if err != nil || relKey == "" || relKey == "." || strings.HasPrefix(relKey, "..") {
			return errPathNotAllowed("File is outside the workspace folder.")
		}
		relKey = filepath.ToSlash(relKey)

		ensureFileFP := func() (string, error) {
			if fileFP != "" {
				return fileFP, nil
			}
			parts := strings.Split(relKey, "/")
			cur := dirFD
			ownsCur := false
			for _, seg := range parts[:len(parts)-1] {
				next, oerr := confined.OpenChildDirNoFollow(cur, seg)
				if ownsCur {
					_ = cur.Close()
				}
				if oerr != nil {
					if errors.Is(oerr, confined.ErrSymlink) {
						return "", errPathNotAllowed("Refusing to follow symbolic link inside workspace.")
					}
					return "", errNotFound("This file is no longer available.")
				}
				cur = next
				ownsCur = true
			}
			if ownsCur {
				defer cur.Close()
			}
			fp, ferr := ComputeFingerprint(cur, parts[len(parts)-1])
			if ferr != nil {
				if errors.Is(ferr, confined.ErrOnlineOnly) {
					return "", errFileOnlineOnly(filepath.Base(filePath))
				}
				if errors.Is(ferr, confined.ErrSymlink) || errors.Is(ferr, confined.ErrNotRegular) {
					return "", errPathNotAllowed("Refusing to access symbolic link or non-regular file.")
				}
				return "", errConflict(fmt.Sprintf("Could not fingerprint %s: %v", filepath.Base(filePath), ferr))
			}
			fileFP = fp
			return fileFP, nil
		}

		// Partition updates matching src/wgsextract_cli/core/sample_state.py:WorkspaceState.override():
		// folder-wide shared overrides, per-file non-empty overrides, and removals.
		shared := make(map[string]string)
		own := make(map[string]string)
		removed := make(map[string]struct{})
		for fact, val := range overrides {
			if val == "" {
				removed[fact] = struct{}{}
				continue
			}
			if isGenomeFolder && fact == "sex" {
				shared[fact] = val
			} else {
				own[fact] = val
			}
		}

		var fileTbl map[string]any
		if existing, ok := overrideTbl[relKey].(map[string]any); ok {
			fileTbl = existing
		}
		if len(own) > 0 {
			fp, ferr := ensureFileFP()
			if ferr != nil {
				return ferr
			}
			// Discard stale per-file overrides when the file fingerprint changed so an edit
			// (e.g. platform) never revalidates an old sample's sex for a replacement file.
			if fileTbl == nil {
				fileTbl = map[string]any{}
			} else if oldFP, _ := fileTbl["fingerprint"].(string); oldFP != fp {
				fileTbl = map[string]any{}
			}
			fileTbl["fingerprint"] = fp
			for k, v := range own {
				fileTbl[k] = v
			}
		}
		for k, v := range shared {
			overrideTbl[k] = v
		}
		for k := range removed {
			if isGenomeFolder && k == "sex" {
				delete(overrideTbl, k)
			}
			if fileTbl != nil {
				delete(fileTbl, k)
			}
		}
		if fileTbl != nil {
			if len(fileTbl) == 0 || (len(fileTbl) == 1 && fileTbl["fingerprint"] != nil) {
				delete(overrideTbl, relKey)
			} else {
				overrideTbl[relKey] = fileTbl
			}
		}

		if len(overrideTbl) == 0 {
			delete(raw, "override")
		} else {
			raw["override"] = overrideTbl
		}

		encoded, merr := toml.Marshal(raw)
		if merr != nil {
			return errCatalogSaveFailed(folderPath, merr)
		}
		out := append([]byte(sampleWorkspaceHeader), encoded...)
		if len(out) == 0 || out[len(out)-1] != '\n' {
			out = append(out, '\n')
		}
		if int64(len(out)) > MaxWorkspaceBytes {
			return errEditLimit()
		}
		if werr := confined.WriteFileAtomicInDir(dirFD, WorkspaceFileName, out, 0o600); werr != nil {
			if errors.Is(werr, confined.ErrSymlink) || errors.Is(werr, confined.ErrNotRegular) {
				return errPathNotAllowed("Refusing to write workspace through a symbolic link or non-regular file.")
			}
			if errors.Is(werr, confined.ErrOnlineOnly) {
				return errOnlineOnly("wgsextract.sample.toml is online-only; make it available offline first.")
			}
			return errCatalogSaveFailed(folderPath, werr)
		}
		return nil
	})
	if lockErr != nil {
		mapped := mapConfinedLockError(WorkspaceFileName, lockErr)
		if _, ok := AsAPIError(mapped); ok {
			return mapped
		}
		return errCatalogSaveFailed(folderPath, mapped)
	}
	return nil
}

// migrateLegacyRegistryToMyGenomes performs the idempotent startup migration of legacy
// library.json assignments and person edits into My Genomes genome-config.toml entries.
func migrateLegacyRegistryToMyGenomes(
	ctx context.Context,
	myGenomesRoot string,
	registryPath string,
	isOnlineOnly func(context.Context, string) (bool, error),
) {
	if strings.TrimSpace(myGenomesRoot) == "" || strings.TrimSpace(registryPath) == "" {
		return
	}
	normMG := normalizeConfiguredPath(myGenomesRoot)
	if normMG == "" || IsNetworkPath(normMG) {
		return
	}
	type deferral struct{ folder, reason string }
	counts := make(map[deferral]int)
	var deferrals []deferral
	recordDeferral := func(folder, reason string) {
		key := deferral{folder, reason}
		if counts[key] == 0 {
			deferrals = append(deferrals, key)
		}
		counts[key]++
	}
	defer func() {
		for _, key := range deferrals {
			log.Printf("wgsextractd: library startup migration deferred: folder %q: %s (count=%d)", key.folder, key.reason, counts[key])
		}
	}()
	regRes := ReadRegistryFile(ctx, registryPath, isOnlineOnly)
	if regRes.Status != RegistryOK || regRes.File == nil {
		if regRes.Status != RegistryAbsent {
			recordDeferral(filepath.Dir(registryPath), fmt.Sprintf("registry read failed: %v", regRes.Err))
		}
		return
	}
	reg := regRes.File
	loadedRev := reg.Revision
	hasPersonWork := len(reg.Assignments) != 0 || len(reg.People) != 0
	hasHeldPerson := false
	for _, visibility := range reg.Visibility {
		if visibility.Primary != nil && visibility.Primary.PersonID != "" {
			hasHeldPerson = true
			break
		}
	}
	if !hasPersonWork && !hasHeldPerson {
		return
	}

	// Discover existing folders completely before deciding a legacy person needs
	// a new folder. A refused read is not evidence that its folder is absent.
	// An unreadable catalog may hold any legacy ID, so defer all people until
	// discovery succeeds rather than risk creating a duplicate folder.
	folderByPersonID := make(map[string]string)
	folderByLegacyID := make(map[string]string)
	discoveryFolder := normMG
	err := dataless.WithoutMaterialization(func() error {
		if hasPersonWork {
			if err := ensureLocalDirNoFollow(normMG); err != nil {
				return err
			}
		}
		// Held defaults alone may repair an existing catalogue, never create it.
		rootFD, err := confined.OpenDirNoFollow(normMG)
		if err != nil {
			return err
		}
		defer rootFD.Close()
		names, err := rootFD.Readdirnames(-1)
		if err != nil {
			return err
		}
		for _, name := range names {
			if !IsVisibleName(name) {
				continue
			}
			discoveryFolder = filepath.Join(normMG, name)
			meta, err := confined.StatChildNoFollow(rootFD, name)
			if err != nil {
				return err
			}
			if meta.IsSymlink || !meta.IsDir {
				continue
			}
			folder := filepath.Join(normMG, name)
			folderByPersonID[PathID(folder)] = folder
			childFD, err := confined.OpenChildDirNoFollow(rootFD, name)
			if err != nil {
				return err
			}
			res, _ := ReadGenomeConfigConfined(ctx, childFD, folder, isOnlineOnly)
			_ = childFD.Close()
			if res.Unreadable {
				return res.Err
			}
			if res.Entry != nil && res.Entry.Raw != nil {
				if entTbl, ok := res.Entry.Raw["entry"].(map[string]any); ok {
					if lid, ok := entTbl["legacy_person_id"].(string); ok && lid != "" {
						folderByLegacyID[lid] = folder
					}
				}
			}
		}
		return nil
	})
	if err != nil {
		if hasPersonWork || discoveryFolder != normMG || !errors.Is(err, os.ErrNotExist) {
			recordDeferral(discoveryFolder, err.Error())
		}
		return
	}

	type migratedItem struct {
		fileID   string
		assign   RegistryAssignment
		filePath string
		meta     confined.FileMeta
		role     string
	}
	grouped := make(map[string][]migratedItem)
	deferred := make(map[string]bool)

	for fileID, assign := range reg.Assignments {
		loc := strings.TrimSpace(assign.Location)
		if loc == "" || IsNetworkPath(loc) || !filepath.IsAbs(loc) {
			deferred[assign.Person] = true
			recordDeferral(filepath.Dir(loc), "source location is unusable")
			continue
		}
		cleaned := filepath.Clean(loc)
		parentDir := filepath.Dir(cleaned)
		base := filepath.Base(cleaned)
		if !IsVisibleName(base) {
			deferred[assign.Person] = true
			recordDeferral(parentDir, "source name is hidden or invalid")
			continue
		}
		var meta confined.FileMeta
		var detectedKind FileKind
		// Source errors can include filenames; log only this fixed reason and the parent.
		sourceFailure := "source access failed"
		err := dataless.WithoutMaterialization(func() error {
			parentFD, err := confined.OpenDirNoFollow(parentDir)
			if err != nil {
				return err
			}
			defer parentFD.Close()
			meta, err = confined.StatChildNoFollow(parentFD, base)
			if err != nil {
				return err
			}
			if meta.IsSymlink {
				return confined.ErrSymlink
			}
			if !meta.IsRegular {
				return confined.ErrNotRegular
			}
			if meta.IsOnlineOnly {
				return confined.ErrOnlineOnly
			}
			if isOnlineOnly != nil {
				off, err := isOnlineOnly(ctx, cleaned)
				if err != nil {
					return err
				}
				if off {
					return confined.ErrOnlineOnly
				}
			}
			suffixKind, needsContent := ClassifyBySuffix(base)
			if needsContent {
				sourceFailure = "source content read failed"
				insp, err := inspectChildFile(parentFD, filepath.Base(parentDir), base, meta, suffixKind, needsContent)
				if err != nil {
					return err
				}
				if insp.OnlineOnly {
					return confined.ErrOnlineOnly
				}
				if !insp.HeaderOnlySkipped {
					detectedKind = insp.Kind
				}
			} else {
				detectedKind = suffixKind
			}
			return nil
		})
		if err != nil {
			deferred[assign.Person] = true
			if errors.Is(err, confined.ErrOnlineOnly) {
				sourceFailure = "source is online-only"
			}
			recordDeferral(parentDir, sourceFailure)
			continue
		}
		role := roleForFileKind(detectedKind)
		if role == "" {
			deferred[assign.Person] = true
			recordDeferral(parentDir, "source type is unrecognized or header-only")
			continue
		}
		grouped[assign.Person] = append(grouped[assign.Person], migratedItem{
			fileID:   fileID,
			assign:   assign,
			filePath: cleaned,
			meta:     meta,
			role:     role,
		})
	}

	readEntry := func(folder string) (*MyGenomesEntry, error) {
		var entry *MyGenomesEntry
		err := dataless.WithoutMaterialization(func() error {
			dirFD, err := confined.OpenDirNoFollow(folder)
			if err != nil {
				return err
			}
			defer dirFD.Close()
			res, _ := ReadGenomeConfigConfined(ctx, dirFD, folder, isOnlineOnly)
			if res.Unreadable {
				return res.Err
			}
			entry = res.Entry
			return nil
		})
		if err != nil {
			recordDeferral(folder, err.Error())
		}
		return entry, err
	}

	// Helper: migrate RegistryPerson.Primary file-ID selections into entry.PrimaryBySlot.
	// Returns any unresolved primary slot mappings that must be preserved in library.json.
	migratePrimaries := func(entry *MyGenomesEntry, edit RegistryPerson, items []migratedItem) (map[string]string, error) {
		if len(edit.Primary) == 0 {
			return nil, nil
		}
		pathByFileID := make(map[string]string)
		for _, it := range items {
			pathByFileID[it.fileID] = it.filePath
			pathByFileID[PathID(it.filePath)] = it.filePath
		}
		for _, cf := range entry.Files {
			if cf.Path != "" {
				pathByFileID[PathID(cf.Path)] = cf.Path
			}
		}
		for _, p := range entry.PrimaryBySlot {
			if p != "" {
				pathByFileID[PathID(p)] = p
			}
		}
		err := dataless.WithoutMaterialization(func() error {
			dirFD, err := confined.OpenDirNoFollow(entry.Folder)
			if err != nil {
				return err
			}
			defer dirFD.Close()
			names, err := dirFD.Readdirnames(-1)
			if err != nil {
				return err
			}
			for _, n := range names {
				if !IsVisibleName(n) {
					continue
				}
				m, err := confined.StatChildNoFollow(dirFD, n)
				if err != nil {
					return err
				}
				if !m.IsSymlink && m.IsRegular {
					fp := filepath.Join(entry.Folder, n)
					pathByFileID[PathID(fp)] = fp
				}
			}
			return nil
		})
		if err != nil {
			recordDeferral(entry.Folder, err.Error())
			return nil, err
		}
		unresolved := make(map[string]string)
		readPaths, hasReads, readConflict := registryReadOverride(entryReadPaths(entry), edit.Primary, pathByFileID)
		if hasReads && !readConflict {
			applyEntryReadPaths(entry, readPaths)
		}
		for slot, fid := range edit.Primary {
			if isReadSlot(slot) {
				if readConflict {
					unresolved[slot] = fid
				}
				continue
			}
			if _, valid := primarySlotSet[slot]; !valid {
				unresolved[slot] = fid
				continue
			}
			if targetPath := pathByFileID[fid]; targetPath != "" {
				if entry.PrimaryBySlot == nil {
					entry.PrimaryBySlot = map[string]string{}
				}
				if entry.PrimaryByPathKey == nil {
					entry.PrimaryByPathKey = map[string]string{}
				}
				entry.PrimaryBySlot[slot] = targetPath
				entry.PrimaryByPathKey[PathKey(targetPath)] = slot
			} else {
				unresolved[slot] = fid
			}
		}

		return unresolved, nil
	}

	storeUnresolved := func(oldID, canonicalID string, unresolved map[string]string) {
		if oldID != canonicalID {
			for fid, visibility := range reg.Visibility {
				if visibility.Primary != nil && visibility.Primary.PersonID == oldID {
					held := *visibility.Primary
					held.PersonID = canonicalID
					visibility.Primary = &held
					reg.Visibility[fid] = visibility
				}
			}
		}
		delete(reg.People, oldID)
		if len(unresolved) == 0 {
			return
		}
		existing := reg.People[canonicalID]
		if existing.Primary == nil {
			existing.Primary = map[string]string{}
		}
		hasCanonicalReads := false
		for slot := range existing.Primary {
			hasCanonicalReads = hasCanonicalReads || isReadSlot(slot)
		}
		for slot, fid := range unresolved {
			if hasCanonicalReads && isReadSlot(slot) {
				continue
			}
			if _, set := existing.Primary[slot]; !set {
				existing.Primary[slot] = fid
			}
		}
		reg.People[canonicalID] = existing
	}
	modified := false
	// Older migrations may have consumed the person while leaving held defaults
	// under its legacy ID. The persisted folder marker supplies the canonical ID.
	for fid, visibility := range reg.Visibility {
		if visibility.Primary == nil {
			continue
		}
		folder, ok := folderByLegacyID[visibility.Primary.PersonID]
		if !ok {
			continue
		}
		canonicalID := PathID(folder)
		if visibility.Primary.PersonID == canonicalID {
			continue
		}
		held := *visibility.Primary
		held.PersonID = canonicalID
		visibility.Primary = &held
		reg.Visibility[fid] = visibility
		modified = true
	}
	// 1. Migrate person metadata edits for existing MyGenomes folders without assignments.
	for personID, edit := range reg.People {
		if deferred[personID] || (len(grouped[personID]) > 0 && !edit.Removed) {
			continue
		}
		folder, ok := folderByPersonID[personID]
		if !ok {
			folder, ok = folderByLegacyID[personID]
		}
		if !ok {
			continue
		}
		// The grouped pass must not consume a removal if its catalog read or write fails.
		if edit.Removed {
			deferred[personID] = true
		}
		entry, err := readEntry(folder)
		if err != nil {
			continue
		}
		if entry == nil {
			entry = &MyGenomesEntry{
				Folder:           folder,
				Name:             filepath.Base(folder),
				Kind:             "genome",
				PrimaryBySlot:    map[string]string{},
				PrimaryByPathKey: map[string]string{},
				OriginByPathKey:  map[string]Origin{},
				ExcludedPathKeys: map[string]struct{}{},
			}
		}
		var unresolvedPrimary map[string]string
		if edit.Removed {
			entry.Removed = true
		} else {
			if strings.TrimSpace(edit.Name) != "" {
				entry.Name = strings.TrimSpace(edit.Name)
			}
			if edit.Note != "" {
				entry.Note = edit.Note
			}
			if edit.Relationship != "" {
				entry.Relationship = edit.Relationship
			}
			if edit.FirstTested != "" {
				entry.FirstTested = edit.FirstTested
			}
			unresolvedPrimary, err = migratePrimaries(entry, edit, nil)
			if err != nil {
				continue
			}
		}
		if err := dataless.WithoutMaterialization(func() error {
			return WriteGenomeConfigConfined(ctx, entry, isOnlineOnly)
		}); err != nil {
			recordDeferral(entry.Folder, fmt.Sprintf("catalog write failed: %v", err))
			continue
		}
		if edit.Removed {
			for _, it := range grouped[personID] {
				delete(reg.Assignments, it.fileID)
			}
		}
		storeUnresolved(personID, PathID(entry.Folder), unresolvedPrimary)
		modified = true
	}

	// 2. Migrate grouped legacy assignments into MyGenomes entries.
	for personID, items := range grouped {
		if deferred[personID] {
			continue
		}
		edit := reg.People[personID]
		var unresolvedPrimary map[string]string
		canonicalID := personID
		if !edit.Removed {
			name := strings.TrimSpace(edit.Name)
			if name == "" {
				name = strings.TrimSpace(items[0].assign.Name)
			}
			if name == "" {
				name = "Genome"
			}
			var entry *MyGenomesEntry
			folder, hasFolder := folderByPersonID[personID]
			if !hasFolder {
				folder, hasFolder = folderByLegacyID[personID]
			}
			if hasFolder {
				var err error
				entry, err = readEntry(folder)
				if err != nil {
					continue
				}
				if entry == nil {
					entry = &MyGenomesEntry{
						Folder:           folder,
						Name:             name,
						Kind:             "genome",
						PrimaryBySlot:    map[string]string{},
						PrimaryByPathKey: map[string]string{},
						OriginByPathKey:  map[string]Origin{},
						ExcludedPathKeys: map[string]struct{}{},
					}
				}
			} else {
				var created *MyGenomesEntry
				cerr := dataless.WithoutMaterialization(func() error {
					var err error
					created, err = createMyGenomesEntryWithLegacyIDConfined(ctx, normMG, name, "genome", edit.Note, edit.Relationship, edit.FirstTested, personID, isOnlineOnly)
					return err
				})
				if cerr != nil {
					recordDeferral(normMG, "genome folder creation failed")
					continue
				}
				entry = created
				folderByLegacyID[personID] = entry.Folder
			}
			if entry.Raw == nil {
				entry.Raw = make(map[string]any)
			}
			entRaw, _ := entry.Raw["entry"].(map[string]any)
			if entRaw == nil {
				entRaw = make(map[string]any)
			}
			entRaw["legacy_person_id"] = personID
			entry.Raw["entry"] = entRaw
			if strings.TrimSpace(edit.Name) != "" {
				entry.Name = strings.TrimSpace(edit.Name)
			}
			if edit.Note != "" {
				entry.Note = edit.Note
			}
			if edit.Relationship != "" {
				entry.Relationship = edit.Relationship
			}
			if edit.FirstTested != "" {
				entry.FirstTested = edit.FirstTested
			}
			existing := make(map[string]struct{}, len(entry.Files))
			for _, f := range entry.Files {
				existing[PathKey(f.Path)] = struct{}{}
			}
			for _, it := range items {
				pk := PathKey(it.filePath)
				if _, dup := existing[pk]; dup {
					continue
				}
				existing[pk] = struct{}{}
				orig := reg.Origins[it.fileID]
				if orig == "" {
					if IsGeneratedPath(it.filePath) {
						orig = OriginGenerated
					} else {
						orig = OriginLab
					}
				}
				sz := it.meta.Size
				mt := it.meta.MtimeNs / 1_000_000_000
				entry.Files = append(entry.Files, CatalogFileRecord{
					Path:   it.filePath,
					Role:   it.role,
					Origin: orig,
					Size:   &sz,
					Mtime:  &mt,
					User:   true,
				})
			}
			canonicalID = PathID(entry.Folder)
			var err error
			unresolvedPrimary, err = migratePrimaries(entry, edit, items)
			if err != nil {
				continue
			}
			if err := dataless.WithoutMaterialization(func() error {
				return WriteGenomeConfigConfined(ctx, entry, isOnlineOnly)
			}); err != nil {
				recordDeferral(entry.Folder, fmt.Sprintf("catalog write failed: %v", err))
				continue
			}
		}
		for _, it := range items {
			delete(reg.Assignments, it.fileID)
		}
		storeUnresolved(personID, canonicalID, unresolvedPrimary)
		modified = true
	}

	if modified {
		reg.Revision = newHexToken16()
		if err := dataless.WithoutMaterialization(func() error {
			_, err := WriteRegistryFileConfined(ctx, registryPath, reg, regRes.Stamp, loadedRev, isOnlineOnly)
			return err
		}); err != nil {
			recordDeferral(filepath.Dir(registryPath), fmt.Sprintf("registry write failed: %v", err))
			// Leave catalogs intact with legacy_person_id markers so a retry after conflict is idempotent.
			return
		}
	}
}

func roleForFileKind(kind FileKind) string {
	switch kind {
	case KindBAM, KindCRAM:
		return "alignment"
	case KindVCF, KindGVCF:
		return "vcf"
	case KindFASTQ:
		return "fastq"
	case KindRAW:
		return "microarray"
	case KindCFASTA, KindHFASTA:
		return "fasta"
	default:
		return ""
	}
}

func ensureLocalDirNoFollow(absDir string) error {
	cleaned := filepath.Clean(absDir)
	if !filepath.IsAbs(cleaned) || IsNetworkPath(cleaned) || strings.ContainsRune(cleaned, 0) {
		return confined.ErrOutsideRoot
	}
	if fd, err := confined.OpenDirNoFollow(cleaned); err == nil {
		_ = fd.Close()
		return nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	// Walk upward to find the deepest existing directory, then create missing children no-follow.
	var missing []string
	cur := cleaned
	for {
		fd, err := confined.OpenDirNoFollow(cur)
		if err == nil {
			for i := len(missing) - 1; i >= 0; i-- {
				seg := missing[i]
				if cerr := confined.MkdirChildNoFollow(fd, seg, 0o700); cerr != nil && !errors.Is(cerr, os.ErrExist) {
					_ = fd.Close()
					return cerr
				}
				next, oerr := confined.OpenChildDirNoFollow(fd, seg)
				_ = fd.Close()
				if oerr != nil {
					return oerr
				}
				fd = next
			}
			_ = fd.Close()
			return nil
		}
		if !errors.Is(err, os.ErrNotExist) {
			return err
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return err
		}
		missing = append(missing, filepath.Base(cur))
		cur = parent
	}
}
