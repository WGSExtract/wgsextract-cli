package library

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode/utf16"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/policy"
)

// Scanner bounds come from the central policy library limits.
var (
	MaxDepth   = policy.Default().Limits.Library.MaxDepth
	MaxEntries = policy.Default().Limits.Library.MaxEntries
	MaxFiles   = policy.Default().Limits.Library.MaxFiles
)

// Metadata size bounds.
const (
	MaxWorkspaceBytes = 1 << 20 // 1 MiB
	MaxCatalogBytes   = 1 << 20 // 1 MiB
	MaxRegistryBytes  = 4 << 20 // 4 MiB
)

// ErrVisibilityPolicyUnavailable indicates registry visibility metadata exists or failed
// to load in a way that prevents safe remote publication (fail closed).
var ErrVisibilityPolicyUnavailable = errors.New("library visibility metadata is unavailable")

// FileKind matches GenomeKind in src/wgsextract_cli/server/transport.py.
type FileKind string

const (
	KindBAM     FileKind = "BAM"
	KindCRAM    FileKind = "CRAM"
	KindVCF     FileKind = "VCF"
	KindGVCF    FileKind = "gVCF"
	KindFASTQ   FileKind = "FASTQ"
	KindRAW     FileKind = "RAW"
	KindDFASTA  FileKind = "dFASTA"
	KindHFASTA  FileKind = "hFASTA"
	KindUnknown FileKind = "unknown"
)

// FileStatus matches LibraryFileRequired.status in transport.py.
type FileStatus string

const (
	StatusReady      FileStatus = "ready"
	StatusNeedsFix   FileStatus = "needs_fix"
	StatusOnlineOnly FileStatus = "online_only"
)

// Origin matches core/mygenomes/files.py Origin.
type Origin string

const (
	OriginLab       Origin = "lab"
	OriginGenerated Origin = "generated"
)

// FileStamp captures kernel stat identity for change detection and generation tokens.
// On Windows, CtimeNs holds NTFS ChangeTime (for internal cache invalidation) while
// BirthTimeNs holds CreationTime (matching Python's stat_identity_time_ns).
type FileStamp struct {
	Dev         uint64 `json:"dev"`
	Ino         uint64 `json:"ino"`
	Size        int64  `json:"size"`
	MtimeNs     int64  `json:"mtime_ns"`
	CtimeNs     int64  `json:"ctime_ns"`
	BirthTimeNs int64  `json:"birthtime_ns"`
}

// Tuple returns the 5-element integer stamp matching Python's file_stamp().
func (s FileStamp) Tuple() [5]int64 {
	return s.PythonTuple()
}

// PythonTuple returns the 5-element integer stamp matching Python's file_stamp()
// (using BirthTimeNs when set, which equals CreationTime on Windows and CtimeNs on Unix).
func (s FileStamp) PythonTuple() [5]int64 {
	identityNs := s.BirthTimeNs
	if identityNs == 0 {
		identityNs = s.CtimeNs
	}
	return [5]int64{int64(s.Dev), int64(s.Ino), s.Size, s.MtimeNs, identityNs}
}

// LibrarySex matches LibrarySex in src/wgsextract_cli/server/transport.py.
type LibrarySex struct {
	Value      string `json:"value"`
	Method     string `json:"method"`
	Confidence string `json:"confidence"`
	Declared   bool   `json:"declared"`
}

// Clone returns a deep copy of LibrarySex.
func (s *LibrarySex) Clone() *LibrarySex {
	if s == nil {
		return nil
	}
	cp := *s
	return &cp
}

// LibraryReadiness matches LibraryReadiness in src/wgsextract_cli/server/transport.py.
type LibraryReadiness struct {
	Index               string   `json:"index,omitempty"`
	IndexBlocker        string   `json:"index_blocker,omitempty"`
	VariantProblem      string   `json:"variant_problem,omitempty"`
	VariantCheckPending bool     `json:"variant_check_pending,omitempty"`
	PlainVCF            bool     `json:"plain_vcf,omitempty"`
	QuickCompress       bool     `json:"quick_compress,omitempty"`
	QuickSort           bool     `json:"quick_sort,omitempty"`
	FastqUncompressed   bool     `json:"fastq_uncompressed,omitempty"`
	CoordinateSorted    *bool    `json:"coordinate_sorted,omitempty"`
	Repairs             []any    `json:"repairs,omitempty"`
	PossibleSources     []string `json:"possible_source_names,omitempty"`
}

// Clone returns a deep copy of LibraryReadiness.
func (r *LibraryReadiness) Clone() *LibraryReadiness {
	if r == nil {
		return nil
	}
	cp := *r
	if r.CoordinateSorted != nil {
		v := *r.CoordinateSorted
		cp.CoordinateSorted = &v
	}
	if len(r.Repairs) > 0 {
		cp.Repairs = append([]any(nil), r.Repairs...)
	}
	if len(r.PossibleSources) > 0 {
		cp.PossibleSources = append([]string(nil), r.PossibleSources...)
	}
	return &cp
}

// CoverageChromosome matches CoverageChromosome in src/wgsextract_cli/server/transport.py.
type CoverageChromosome struct {
	Name       string   `json:"name"`
	Depth      *float64 `json:"depth,omitempty"`
	BreadthPct *float64 `json:"breadth_pct,omitempty"`
}

// Clone returns a deep copy of CoverageChromosome.
func (c CoverageChromosome) Clone() CoverageChromosome {
	cp := c
	if c.Depth != nil {
		v := *c.Depth
		cp.Depth = &v
	}
	if c.BreadthPct != nil {
		v := *c.BreadthPct
		cp.BreadthPct = &v
	}
	return cp
}

// CoverageSummary matches CoverageSummary in src/wgsextract_cli/server/transport.py.
type CoverageSummary struct {
	JobID         string               `json:"job_id"`
	Scope         string               `json:"scope"`
	Region        string               `json:"region,omitempty"`
	Sampled       bool                 `json:"sampled"`
	DepthMethod   string               `json:"depth_method,omitempty"`
	BreadthMethod string               `json:"breadth_method,omitempty"`
	NGapsExcluded *bool                `json:"n_gaps_excluded,omitempty"`
	MeanDepth     *float64             `json:"mean_depth,omitempty"`
	MappedPct     *float64             `json:"mapped_pct,omitempty"`
	ReadLength    *float64             `json:"read_length,omitempty"`
	Paired        *bool                `json:"paired,omitempty"`
	SexEvidence   *LibrarySex          `json:"sex_evidence,omitempty"`
	Chromosomes   []CoverageChromosome `json:"chromosomes"`
}

// Clone returns a deep copy of CoverageSummary.
func (s *CoverageSummary) Clone() *CoverageSummary {
	if s == nil {
		return nil
	}
	cp := *s
	if s.NGapsExcluded != nil {
		v := *s.NGapsExcluded
		cp.NGapsExcluded = &v
	}
	if s.MeanDepth != nil {
		v := *s.MeanDepth
		cp.MeanDepth = &v
	}
	if s.MappedPct != nil {
		v := *s.MappedPct
		cp.MappedPct = &v
	}
	if s.ReadLength != nil {
		v := *s.ReadLength
		cp.ReadLength = &v
	}
	if s.Paired != nil {
		v := *s.Paired
		cp.Paired = &v
	}
	cp.SexEvidence = s.SexEvidence.Clone()
	cp.Chromosomes = make([]CoverageChromosome, len(s.Chromosomes))
	for i, row := range s.Chromosomes {
		cp.Chromosomes[i] = row.Clone()
	}
	return &cp
}

// CoverageFileTarget identifies a visible local BAM/CRAM file eligible for saved
// coverage job enrichment, together with any scanner-authorized root aliases.
type CoverageFileTarget struct {
	FileID  string
	Path    string
	Aliases []string
	Stamp   FileStamp
}

// LibrarySelection matches LibrarySelection in src/wgsextract_cli/server/transport.py.
type LibrarySelection struct {
	Root        string `json:"root"`
	Path        string `json:"path"`
	FileVersion string `json:"file_version"`
}

// LibraryFile matches LibraryFile in src/wgsextract_cli/server/transport.py.
// Native-only metadata (OnlineOnly, RefSignature, CompanionIDs) stays internal (json:"-")
// so wire JSON matches transport.py exactly.
type LibraryFile struct {
	ID               string            `json:"id"`
	Name             string            `json:"name"`
	Kind             FileKind          `json:"kind"`
	SizeBytes        int64             `json:"size_bytes"`
	Status           FileStatus        `json:"status"`
	OnlineOnly       bool              `json:"-"`
	Generation       string            `json:"generation,omitempty"`
	Build            string            `json:"build,omitempty"`
	Ref              string            `json:"ref,omitempty"`
	RefSignature     string            `json:"-"`
	Depth            *float64          `json:"depth,omitempty"`
	DepthEstimated   bool              `json:"depth_estimated,omitempty"`
	Coverage         *CoverageSummary  `json:"coverage,omitempty"`
	Sex              string            `json:"sex,omitempty"`
	SexEvidence      *LibrarySex       `json:"sex_evidence,omitempty"`
	ObservedSex      *LibrarySex       `json:"observed_sex,omitempty"`
	Caller           string            `json:"caller,omitempty"`
	Kit              string            `json:"kit,omitempty"`
	Location         string            `json:"location,omitempty"`
	Folder           string            `json:"folder,omitempty"`
	Readiness        *LibraryReadiness `json:"readiness,omitempty"`
	Selection        *LibrarySelection `json:"selection,omitempty"`
	CompressedCopyID string            `json:"compressed_copy_id,omitempty"`
	Job              string            `json:"job,omitempty"`
	SourceIDs        []string          `json:"source_ids,omitempty"`
	ResultIDs        []string          `json:"result_ids,omitempty"`
	SourcesComplete  bool              `json:"sources_complete,omitempty"`
	CompanionIDs     []string          `json:"-"`
	Origin           Origin            `json:"origin,omitempty"`
	Primary          bool              `json:"primary,omitempty"`

	// withholdRemote is set when an enclosing genome-config.toml is unreadable/online-only,
	// causing RedactForRemote to fail closed and withhold this file from remote publication.
	withholdRemote bool
}

// Clone returns a deep copy of LibraryFile.
func (f LibraryFile) Clone() LibraryFile {
	cp := f
	if f.Depth != nil {
		v := *f.Depth
		cp.Depth = &v
	}
	cp.Coverage = f.Coverage.Clone()
	cp.SexEvidence = f.SexEvidence.Clone()
	cp.ObservedSex = f.ObservedSex.Clone()
	cp.Readiness = f.Readiness.Clone()
	if f.Selection != nil {
		sel := *f.Selection
		cp.Selection = &sel
	}
	if len(f.SourceIDs) > 0 {
		cp.SourceIDs = append([]string(nil), f.SourceIDs...)
	}
	if len(f.ResultIDs) > 0 {
		cp.ResultIDs = append([]string(nil), f.ResultIDs...)
	}
	if len(f.CompanionIDs) > 0 {
		cp.CompanionIDs = append([]string(nil), f.CompanionIDs...)
	}
	return cp
}

// LibraryPerson matches LibraryPerson in src/wgsextract_cli/server/transport.py.
type LibraryPerson struct {
	ID                string         `json:"id"`
	Name              string         `json:"name"`
	Files             []LibraryFile  `json:"files"`
	Note              string         `json:"note,omitempty"`
	Relationship      string         `json:"relationship,omitempty"`
	FirstTested       string         `json:"first_tested,omitempty"`
	Folder            string         `json:"folder,omitempty"`
	Location          string         `json:"location,omitempty"`
	Avatar            *LibraryAvatar `json:"avatar,omitempty"`
	SexEvidence       *LibrarySex    `json:"sex_evidence,omitempty"`
	CatalogUnreadable bool           `json:"catalog_unreadable,omitempty"`
}

// Clone returns a deep copy of LibraryPerson.
func (p LibraryPerson) Clone() LibraryPerson {
	cp := p
	cp.Files = make([]LibraryFile, len(p.Files))
	for i, f := range p.Files {
		cp.Files[i] = f.Clone()
	}
	cp.Avatar = p.Avatar.Clone()
	cp.SexEvidence = p.SexEvidence.Clone()
	return cp
}

// Library matches Library in src/wgsextract_cli/server/transport.py.
type Library struct {
	People     []LibraryPerson `json:"people"`
	Unassigned []LibraryFile   `json:"unassigned"`
	Unlisted   []LibraryFile   `json:"unlisted"`
	Truncated  bool            `json:"truncated"`
	Version    string          `json:"version"`
}

// Clone returns a deep copy of Library.
func (l *Library) Clone() *Library {
	if l == nil {
		return nil
	}
	cp := &Library{
		People:     make([]LibraryPerson, len(l.People)),
		Unassigned: make([]LibraryFile, len(l.Unassigned)),
		Unlisted:   make([]LibraryFile, len(l.Unlisted)),
		Truncated:  l.Truncated,
		Version:    l.Version,
	}
	for i, p := range l.People {
		cp.People[i] = p.Clone()
	}
	for i, f := range l.Unassigned {
		cp.Unassigned[i] = f.Clone()
	}
	for i, f := range l.Unlisted {
		cp.Unlisted[i] = f.Clone()
	}
	return cp
}

// RedactForSummary returns a copy matching desktop GET /v1/library (without include_unlisted=1):
// unlisted files, absolute locations, generations, selections, and repair paths are omitted.
func (l *Library) RedactForSummary() *Library {
	cp := l.Clone()
	if cp == nil {
		return nil
	}
	cp.Unlisted = []LibraryFile{}
	for i := range cp.People {
		cp.People[i].Location = ""
		for j := range cp.People[i].Files {
			stripFileDesktopDetails(&cp.People[i].Files[j], false)
		}
	}
	for i := range cp.Unassigned {
		stripFileDesktopDetails(&cp.Unassigned[i], false)
	}
	return cp
}

var (
	winDrivePathRe    = regexp.MustCompile(`(?i)(?:^|[^A-Za-z0-9])[A-Za-z]:`)
	unixAbsPathRe     = regexp.MustCompile(`(?:^|[\s:=(\["',;])/(?:[A-Za-z0-9._~-])`)
	homeRelPathRe     = regexp.MustCompile(`(?:^|[\s:=(\["',;])~/`)
	dotRelPathRe      = regexp.MustCompile(`(?:^|[\s:=(\["',;])\.\.?/`)
	multiSlashPathRe  = regexp.MustCompile(`[^/\s]+/[^/\s]+/[^/\s]+`)
	fileURIRe         = regexp.MustCompile(`(?i)\bfile://`)
	safeRemoteTokenRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._ +-]{0,63}$`)
	safeSexValues     = map[string]bool{
		"Male": true, "Female": true, "Other": true, "Unknown": true,
		"XY": true, "XX": true, "XXY": true, "X0": true, "XXX": true, "XYY": true,
	}
	allowedRemoteSexMethods = map[string]string{
		"declared":                                                              "declared",
		"recorded evidence":                                                     "recorded evidence",
		"chrX/chrY depth":                                                       "chrX/chrY depth",
		"chrX/chrY ratio":                                                       "chrX/chrY ratio",
		"non-PAR chrX/chrY genotypes":                                           "non-PAR chrX/chrY genotypes",
		"non-PAR chrX/chrY consensus calls":                                     "non-PAR chrX/chrY consensus calls",
		"microarray sex-chromosome markers":                                     "microarray sex-chromosome markers",
		"GRCh37/38 sampled non-PAR depth / autosomal depth (screening)":         "GRCh37/38 sampled non-PAR depth / autosomal depth (screening)",
		"CHM13v2.0 sampled non-PAR depth / autosomal depth (screening)":         "CHM13v2.0 sampled non-PAR depth / autosomal depth (screening)",
		"GRCh37/38 sampled non-PAR read density / autosomal density (low-pass screening)": "GRCh37/38 sampled non-PAR read density / autosomal density (low-pass screening)",
		"CHM13v2.0 sampled non-PAR read density / autosomal density (low-pass screening)": "CHM13v2.0 sampled non-PAR read density / autosomal density (low-pass screening)",
		"no sex-chromosome evidence":                                            "no sex-chromosome evidence",
		"no conclusive sex evidence across files":                               "no conclusive sex evidence across files",
		"files disagree about sample sex":                                       "files disagree about sample sex",
		"insufficient or conflicting non-PAR genotypes":                         "insufficient or conflicting non-PAR genotypes",
		"insufficient or conflicting non-PAR consensus calls":                   "insufficient or conflicting non-PAR consensus calls",
		"insufficient microarray sex-chromosome markers":                        "insufficient microarray sex-chromosome markers",
		"insufficient non-PAR depth or assay scope":                             "insufficient non-PAR depth or assay scope",
		"thin evidence in the quick non-PAR depth screen":                       "thin evidence in the quick non-PAR depth screen",
		"non-PAR measurement unavailable":                                       "non-PAR measurement unavailable",
		"non-PAR sampling or autosomal baseline unavailable":                    "non-PAR sampling or autosomal baseline unavailable",
		"no local index; sex was not checked":                                   "no local index; sex was not checked",
		"this file type has no quick sex detector":                              "this file type has no quick sex detector",
		"the file could not be confirmed to describe exactly one sample":        "the file could not be confirmed to describe exactly one sample",
		"missing recognised chrX/chrY assembly coordinates":                     "missing recognised chrX/chrY assembly coordinates",
		"reference-filled dFASTA cannot infer sex from callability":             "reference-filled dFASTA cannot infer sex from callability",
		"the file is online-only; sex was not checked":                          "the file is online-only; sex was not checked",
		"local sex-chromosome evidence could not be read":                       "local sex-chromosome evidence could not be read",
		"the input is unavailable for sex screening":                            "the input is unavailable for sex screening",
		"the input changed while screening sex":                                 "the input changed while screening sex",
		"the CRAM reference is not indexed":                                     "the CRAM reference is not indexed",
		"the CRAM reference is outside the allowed folders":                     "the CRAM reference is outside the allowed folders",
		"the CRAM reference is not indexed or is outside the allowed folders":   "the CRAM reference is not indexed or is outside the allowed folders",
		"the supplied FASTA does not match all CRAM contigs":                    "the supplied FASTA does not match all CRAM contigs",
	}
)

// containsPathLikeText reports whether s appears to embed a Unix or Windows filesystem path.
func containsPathLikeText(s string) bool {
	if s == "" {
		return false
	}
	if strings.ContainsRune(s, '\\') || strings.ContainsRune(s, 0) {
		return true
	}
	if winDrivePathRe.MatchString(s) ||
		unixAbsPathRe.MatchString(s) ||
		homeRelPathRe.MatchString(s) ||
		dotRelPathRe.MatchString(s) ||
		multiSlashPathRe.MatchString(s) ||
		fileURIRe.MatchString(s) {
		return true
	}
	return false
}

func sanitizeRemoteToken(s string) string {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" {
		return ""
	}
	if strings.ContainsAny(trimmed, `/\:~`) || containsPathLikeText(trimmed) {
		return ""
	}
	if !safeRemoteTokenRe.MatchString(trimmed) {
		return ""
	}
	return trimmed
}

func sanitizeRemoteLabel(s string) string {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" || containsPathLikeText(trimmed) {
		return ""
	}
	return trimmed
}

func sanitizeRemotePersonName(name string) string {
	trimmed := strings.TrimSpace(name)
	if trimmed == "" || containsPathLikeText(trimmed) {
		return "Person"
	}
	return trimmed
}

func sanitizeRemoteSexValue(v string) string {
	trimmed := strings.TrimSpace(v)
	if safeSexValues[trimmed] {
		return trimmed
	}
	return ""
}

func sanitizeRemoteSex(s *LibrarySex) *LibrarySex {
	if s == nil {
		return nil
	}
	val := sanitizeRemoteSexValue(s.Value)
	if val == "" {
		return nil
	}
	method, ok := allowedRemoteSexMethods[strings.TrimSpace(s.Method)]
	if !ok {
		if s.Declared {
			method = "declared"
		} else {
			method = "recorded evidence"
		}
	}
	conf := "low"
	switch s.Confidence {
	case "high", "medium":
		conf = s.Confidence
	}
	return &LibrarySex{
		Value:      val,
		Method:     method,
		Confidence: conf,
		Declared:   s.Declared,
	}
}

// RedactForRemote returns a copy safe for remote browser sessions (/api/next/library):
// guarantees zero raw host filesystem paths, folder roots, selections, repair hints,
// unrestricted prose notes, unreadable-catalog entries, or unlisted entries.
func (l *Library) RedactForRemote() *Library {
	cp := l.Clone()
	if cp == nil {
		return nil
	}
	cp.Unlisted = []LibraryFile{}

	filteredPeople := make([]LibraryPerson, 0, len(cp.People))
	for _, p := range cp.People {
		// Fail closed: never publish files/metadata from folders whose genome-config.toml
		// could not be read (hidden/excluded/removed policy cannot be verified).
		if p.CatalogUnreadable {
			continue
		}
		p.Location = ""
		p.Folder = ""
		p.Note = ""
		p.Name = sanitizeRemotePersonName(p.Name)
		p.Relationship = sanitizeRemoteLabel(p.Relationship)
		p.FirstTested = sanitizeRemoteLabel(p.FirstTested)
		p.SexEvidence = sanitizeRemoteSex(p.SexEvidence)
		if p.Avatar != nil {
			if strings.ContainsAny(p.Avatar.Path, `/\:~`) || containsPathLikeText(p.Avatar.Path) || !IsAllowedPhotoMediaType(p.Avatar.MediaType) {
				p.Avatar = nil
			}
		}

		keptFiles := make([]LibraryFile, 0, len(p.Files))
		for _, f := range p.Files {
			if f.withholdRemote {
				continue
			}
			stripFileDesktopDetails(&f, true)
			keptFiles = append(keptFiles, f)
		}
		p.Files = keptFiles
		filteredPeople = append(filteredPeople, p)
	}
	cp.People = filteredPeople

	filteredUnassigned := make([]LibraryFile, 0, len(cp.Unassigned))
	for _, f := range cp.Unassigned {
		if f.withholdRemote {
			continue
		}
		stripFileDesktopDetails(&f, true)
		filteredUnassigned = append(filteredUnassigned, f)
	}
	cp.Unassigned = filteredUnassigned
	return cp
}

func sanitizeRemoteCoverage(c *CoverageSummary) *CoverageSummary {
	if c == nil {
		return nil
	}
	cp := c.Clone()
	if cp.Region != "" && containsPathLikeText(cp.Region) {
		cp.Region = ""
	}
	cp.SexEvidence = sanitizeRemoteSex(cp.SexEvidence)
	kept := make([]CoverageChromosome, 0, len(cp.Chromosomes))
	for _, row := range cp.Chromosomes {
		if row.Name == "" || strings.ContainsAny(row.Name, `/\:~`) || containsPathLikeText(row.Name) {
			continue
		}
		kept = append(kept, row)
	}
	cp.Chromosomes = kept
	return cp
}

func stripFileDesktopDetails(f *LibraryFile, remote bool) {
	f.Location = ""
	f.Generation = ""
	f.Selection = nil
	if remote {
		f.Folder = ""
		f.Build = sanitizeRemoteToken(f.Build)
		f.Ref = sanitizeRemoteToken(f.Ref)
		f.Caller = sanitizeRemoteToken(f.Caller)
		f.Kit = sanitizeRemoteLabel(f.Kit)
		f.Sex = sanitizeRemoteSexValue(f.Sex)
		f.SexEvidence = sanitizeRemoteSex(f.SexEvidence)
		f.ObservedSex = sanitizeRemoteSex(f.ObservedSex)
		f.Coverage = sanitizeRemoteCoverage(f.Coverage)
	}
	if f.Readiness != nil {
		f.Readiness.Repairs = nil
		if remote {
			if containsPathLikeText(f.Readiness.IndexBlocker) {
				f.Readiness.IndexBlocker = ""
			}
			if containsPathLikeText(f.Readiness.VariantProblem) {
				f.Readiness.VariantProblem = ""
			}
			if len(f.Readiness.PossibleSources) > 0 {
				kept := make([]string, 0, len(f.Readiness.PossibleSources))
				for _, src := range f.Readiness.PossibleSources {
					if src != "" && !strings.ContainsAny(src, `/\:~`) && !strings.Contains(src, "..") {
						kept = append(kept, src)
					}
				}
				f.Readiness.PossibleSources = kept
			}
		}
		if !remote {
			f.Readiness.PossibleSources = nil
		}
		if f.Readiness.Index == "" &&
			f.Readiness.IndexBlocker == "" &&
			f.Readiness.VariantProblem == "" &&
			!f.Readiness.VariantCheckPending &&
			!f.Readiness.PlainVCF &&
			!f.Readiness.QuickCompress &&
			!f.Readiness.QuickSort &&
			!f.Readiness.FastqUncompressed &&
			f.Readiness.CoordinateSorted == nil &&
			len(f.Readiness.PossibleSources) == 0 {
			f.Readiness = nil
		}
	}
}

// PathID derives the 64-char hex opaque identifier for a path,
// matching hashlib.sha256(os.fsencode(path)).hexdigest() in library.py.
func PathID(path string) string {
	sum := sha256.Sum256([]byte(path))
	return hex.EncodeToString(sum[:])
}

// FileGeneration computes the canonical per-file generation hash:
// sha256(encoded_json([file.ID, stamp])).hexdigest().
func FileGeneration(fileID string, stamp FileStamp) string {
	raw := encodePythonCanonicalJSON([]any{fileID, stamp.PythonTuple()})
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// encodePythonCanonicalJSON produces bytes identical to Python's
// json.dumps(value, sort_keys=True, separators=(",", ":")).encode() (ensure_ascii=True).
func encodePythonCanonicalJSON(v any) []byte {
	var buf bytes.Buffer
	writePythonJSON(&buf, v)
	return buf.Bytes()
}

func writePythonJSON(buf *bytes.Buffer, v any) {
	switch val := v.(type) {
	case nil:
		buf.WriteString("null")
	case bool:
		if val {
			buf.WriteString("true")
		} else {
			buf.WriteString("false")
		}
	case int:
		buf.WriteString(strconv.Itoa(val))
	case int64:
		buf.WriteString(strconv.FormatInt(val, 10))
	case uint64:
		buf.WriteString(strconv.FormatUint(val, 10))
	case float64:
		if math.IsNaN(val) || math.IsInf(val, 0) {
			buf.WriteString("null")
			return
		}
		s := strconv.FormatFloat(val, 'g', -1, 64)
		if !strings.ContainsAny(s, ".eE") {
			s += ".0"
		}
		buf.WriteString(s)
	case string:
		writePythonJSONString(buf, val)
	case FileKind:
		writePythonJSONString(buf, string(val))
	case FileStatus:
		writePythonJSONString(buf, string(val))
	case Origin:
		writePythonJSONString(buf, string(val))
	case [5]int64:
		buf.WriteByte('[')
		for i, n := range val {
			if i > 0 {
				buf.WriteByte(',')
			}
			buf.WriteString(strconv.FormatInt(n, 10))
		}
		buf.WriteByte(']')
	case []any:
		buf.WriteByte('[')
		for i, elem := range val {
			if i > 0 {
				buf.WriteByte(',')
			}
			writePythonJSON(buf, elem)
		}
		buf.WriteByte(']')
	case map[string][5]int64:
		keys := make([]string, 0, len(val))
		for k := range val {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			writePythonJSONString(buf, k)
			buf.WriteByte(':')
			writePythonJSON(buf, val[k])
		}
		buf.WriteByte('}')
	case map[string]any:
		keys := make([]string, 0, len(val))
		for k := range val {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			writePythonJSONString(buf, k)
			buf.WriteByte(':')
			writePythonJSON(buf, val[k])
		}
		buf.WriteByte('}')
	default:
		writePythonJSONString(buf, fmt.Sprint(val))
	}
}

func writePythonJSONString(buf *bytes.Buffer, s string) {
	buf.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else if r < 0x80 {
				buf.WriteByte(byte(r))
			} else if r <= 0xFFFF {
				fmt.Fprintf(buf, `\u%04x`, r)
			} else {
				r1, r2 := utf16.EncodeRune(r)
				fmt.Fprintf(buf, `\u%04x\u%04x`, r1, r2)
			}
		}
	}
	buf.WriteByte('"')
}

var kindOrder = map[FileKind]int{
	KindCRAM:    0,
	KindBAM:     0,
	KindFASTQ:   1,
	KindGVCF:    2,
	KindVCF:     2,
	KindDFASTA:  3,
	KindHFASTA:  3,
	KindRAW:     3,
	KindUnknown: 4,
}

func kindRank(k FileKind) int {
	if r, ok := kindOrder[k]; ok {
		return r
	}
	return 4
}

// SortFiles sorts files in canonical display order matching file_order() in library.py.
func SortFiles(files []LibraryFile) {
	sort.Slice(files, func(i, j int) bool {
		a, b := files[i], files[j]
		ra, rb := kindRank(a.Kind), kindRank(b.Kind)
		if ra != rb {
			return ra < rb
		}
		fa, fb := strings.ToLower(a.Folder), strings.ToLower(b.Folder)
		if fa != fb {
			return fa < fb
		}
		na, nb := strings.ToLower(a.Name), strings.ToLower(b.Name)
		if na != nb {
			return na < nb
		}
		return a.ID < b.ID
	})
}

// SortPeople sorts people by case-insensitive display name then opaque ID.
func SortPeople(people []LibraryPerson) {
	sort.Slice(people, func(i, j int) bool {
		na, nb := strings.ToLower(people[i].Name), strings.ToLower(people[j].Name)
		if na != nb {
			return na < nb
		}
		return people[i].ID < people[j].ID
	})
}
