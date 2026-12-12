package library

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"unicode/utf8"

	toml "github.com/pelletier/go-toml/v2"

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
	sexDetectorVersion  = 7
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
		"m":      "Male",
		"male":   "Male",
		"f":      "Female",
		"female": "Female",
		"other":  "Other",
		"unk":    "Unknown",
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
	ConfigOnlineOnly bool
	Malformed        bool
}

// CatalogReadResult distinguishes missing vs unreadable/online-only genome-config.toml.
type CatalogReadResult struct {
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

// RegistryFile mirrors the read-only portion of library.json.
type RegistryFile struct {
	Revision    string                        `json:"revision"`
	Assignments map[string]RegistryAssignment `json:"assignments"`
	People      map[string]RegistryPerson     `json:"people"`
	Visibility  map[string]RegistryVisEntry   `json:"visibility"`
	Origins     map[string]Origin             `json:"origins"`
}

// RegistryAssignment mirrors Assignment in library_registry.py.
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

// RegistryPerson mirrors PersonEdit in library_registry.py.
type RegistryPerson struct {
	Name         string            `json:"name,omitempty"`
	Note         string            `json:"note,omitempty"`
	Relationship string            `json:"relationship,omitempty"`
	Created      bool              `json:"created,omitempty"`
	FirstTested  string            `json:"first_tested,omitempty"`
	Primary      map[string]string `json:"primary,omitempty"`
	Removed      bool              `json:"removed,omitempty"`
}

// RegistryVisEntry mirrors Visibility in library_registry.py.
type RegistryVisEntry struct {
	Location string `json:"location"`
	Hidden   bool   `json:"hidden"`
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
	stamp = FileStamp{
		Dev:         meta.Dev,
		Ino:         meta.Ino,
		Size:        meta.Size,
		MtimeNs:     meta.MtimeNs,
		CtimeNs:     meta.CtimeNs,
		BirthTimeNs: meta.BirthTimeNs,
	}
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
		stamp = FileStamp{
			Dev:         fmeta.Dev,
			Ino:         fmeta.Ino,
			Size:        fmeta.Size,
			MtimeNs:     fmeta.MtimeNs,
			CtimeNs:     fmeta.CtimeNs,
			BirthTimeNs: fmeta.BirthTimeNs,
		}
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
				ConfigOnlineOnly: true,
			},
			Unreadable: true,
			OnlineOnly: true,
		}, &stCopy
	}
	if err != nil {
		return CatalogReadResult{Unreadable: true}, &stCopy
	}
	// Reject invalid UTF-8 cleanly (#2665) instead of letting TOML parsing fail unpredictably.
	if !utf8.Valid(data) {
		return CatalogReadResult{Unreadable: true}, &stCopy
	}
	var raw map[string]any
	if err := toml.Unmarshal(data, &raw); err != nil {
		return CatalogReadResult{Unreadable: true}, &stCopy
	}
	entry, malformed := parseGenomeConfigMap(folderPath, raw)
	if malformed {
		return CatalogReadResult{
			Entry:      entry,
			Unreadable: true,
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

// EffectiveOrigin computes whether a file is "lab" or "generated",
// matching library_catalog_sync.py:effective_origin().
func EffectiveOrigin(
	fileID, filePath string,
	registryOrigins map[string]Origin,
	overlays []*MyGenomesEntry,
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
		h := sha256.New()
		fmt.Fprintf(h, "%d:%d:", size, beforeMeta.MtimeNs)
		if size <= 3*browseSampleBytes {
			if _, cerr := io.Copy(h, io.LimitReader(f, 3*browseSampleBytes)); cerr != nil {
				return cerr
			}
		} else {
			buf := make([]byte, browseSampleBytes)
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

// ComputeFileVersion computes the exact file_version hash matching library_browse.py:_file_version().
func ComputeFileVersion(fullPath string, stamp FileStamp, browseFingerprint string) string {
	t := stamp.PythonTuple()
	h := sha256.New()
	h.Write([]byte(fullPath))
	fmt.Fprintf(h, ":(%d, %d, %d, %d, %d):%s", t[0], t[1], t[2], t[3], t[4], browseFingerprint)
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
	_ = dataless.WithoutMaterialization(func() error {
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
		if !math.IsNaN(n) && !math.IsInf(n, 0) && math.Trunc(n) == n {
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
