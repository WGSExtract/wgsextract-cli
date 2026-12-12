package library

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"path/filepath"
	"sort"
	"strings"
)

// Scanner and metadata bounds matching src/wgsextract_cli/server/library.py.
const (
	MaxDepth          = 8
	MaxEntries        = 20_000
	MaxFiles          = 2_000
	MaxWorkspaceBytes = 1 << 20 // 1 MiB
	MaxCatalogBytes   = 1 << 20 // 1 MiB
	MaxRegistryBytes  = 4 << 20 // 4 MiB
)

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
type FileStamp struct {
	Dev     uint64 `json:"dev"`
	Ino     uint64 `json:"ino"`
	Size    int64  `json:"size"`
	MtimeNs int64  `json:"mtime_ns"`
	CtimeNs int64  `json:"ctime_ns"`
}

// Tuple returns the 5-element integer stamp matching Python's file_stamp().
func (s FileStamp) Tuple() [5]int64 {
	return [5]int64{int64(s.Dev), int64(s.Ino), s.Size, s.MtimeNs, s.CtimeNs}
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
	Index             string   `json:"index,omitempty"`
	IndexBlocker      string   `json:"index_blocker,omitempty"`
	VariantProblem    string   `json:"variant_problem,omitempty"`
	PlainVCF          bool     `json:"plain_vcf,omitempty"`
	FastqUncompressed bool     `json:"fastq_uncompressed,omitempty"`
	CoordinateSorted  *bool    `json:"coordinate_sorted,omitempty"`
	Repairs           []any    `json:"repairs,omitempty"`
	PossibleSources   []string `json:"possible_source_names,omitempty"`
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

// LibrarySelection matches LibrarySelection in src/wgsextract_cli/server/transport.py.
type LibrarySelection struct {
	Root        string `json:"root"`
	Path        string `json:"path"`
	FileVersion string `json:"file_version"`
}

// LibraryFile matches LibraryFile in src/wgsextract_cli/server/transport.py.
type LibraryFile struct {
	ID               string            `json:"id"`
	Name             string            `json:"name"`
	Kind             FileKind          `json:"kind"`
	SizeBytes        int64             `json:"size_bytes"`
	Status           FileStatus        `json:"status"`
	OnlineOnly       bool              `json:"online_only,omitempty"`
	Generation       string            `json:"generation,omitempty"`
	Build            string            `json:"build,omitempty"`
	Ref              string            `json:"ref,omitempty"`
	RefSignature     string            `json:"ref_signature,omitempty"`
	Depth            *float64          `json:"depth,omitempty"`
	DepthEstimated   bool              `json:"depth_estimated,omitempty"`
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
	CompanionIDs     []string          `json:"companion_ids,omitempty"`
	Origin           Origin            `json:"origin,omitempty"`
	Primary          bool              `json:"primary,omitempty"`
}

// Clone returns a deep copy of LibraryFile.
func (f LibraryFile) Clone() LibraryFile {
	cp := f
	if f.Depth != nil {
		v := *f.Depth
		cp.Depth = &v
	}
	cp.SexEvidence = f.SexEvidence.Clone()
	cp.ObservedSex = f.ObservedSex.Clone()
	cp.Readiness = f.Readiness.Clone()
	if f.Selection != nil {
		sel := *f.Selection
		cp.Selection = &sel
	}
	if len(f.CompanionIDs) > 0 {
		cp.CompanionIDs = append([]string(nil), f.CompanionIDs...)
	}
	return cp
}

// LibraryPerson matches LibraryPerson in src/wgsextract_cli/server/transport.py.
type LibraryPerson struct {
	ID                string        `json:"id"`
	Name              string        `json:"name"`
	Files             []LibraryFile `json:"files"`
	Note              string        `json:"note,omitempty"`
	Relationship      string        `json:"relationship,omitempty"`
	FirstTested       string        `json:"first_tested,omitempty"`
	Folder            string        `json:"folder,omitempty"`
	Location          string        `json:"location,omitempty"`
	SexEvidence       *LibrarySex   `json:"sex_evidence,omitempty"`
	CatalogUnreadable bool          `json:"catalog_unreadable,omitempty"`
}

// Clone returns a deep copy of LibraryPerson.
func (p LibraryPerson) Clone() LibraryPerson {
	cp := p
	cp.Files = make([]LibraryFile, len(p.Files))
	for i, f := range p.Files {
		cp.Files[i] = f.Clone()
	}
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

// RedactForRemote returns a copy safe for remote browser sessions (/api/next/library):
// guarantees zero raw host filesystem paths, folder roots, selections, repair hints, or unlisted entries.
func (l *Library) RedactForRemote() *Library {
	cp := l.Clone()
	if cp == nil {
		return nil
	}
	cp.Unlisted = []LibraryFile{}
	for i := range cp.People {
		cp.People[i].Location = ""
		cp.People[i].Folder = ""
		for j := range cp.People[i].Files {
			stripFileDesktopDetails(&cp.People[i].Files[j], true)
		}
	}
	for i := range cp.Unassigned {
		stripFileDesktopDetails(&cp.Unassigned[i], true)
	}
	return cp
}

func stripFileDesktopDetails(f *LibraryFile, remote bool) {
	f.Location = ""
	f.Generation = ""
	f.Selection = nil
	if remote {
		f.Folder = ""
		if strings.ContainsAny(f.Ref, "/\\") {
			f.Ref = filepath.Base(strings.ReplaceAll(f.Ref, "\\", "/"))
		}
	}
	if f.Readiness != nil {
		f.Readiness.Repairs = nil
		if f.Readiness.Index == "" &&
			f.Readiness.IndexBlocker == "" &&
			f.Readiness.VariantProblem == "" &&
			!f.Readiness.PlainVCF &&
			!f.Readiness.FastqUncompressed &&
			f.Readiness.CoordinateSorted == nil &&
			len(f.Readiness.PossibleSources) == 0 {
			f.Readiness = nil
		}
	}
}

// PathID derives the 64-char hex opaque identifier for a canonical path,
// matching hashlib.sha256(os.fsencode(path)).hexdigest() in library.py.
func PathID(path string) string {
	sum := sha256.Sum256([]byte(path))
	return hex.EncodeToString(sum[:])
}

// FileGeneration computes the per-file generation hash matching library_snapshot.py.
func FileGeneration(fileID string, stamp FileStamp) string {
	raw, _ := json.Marshal([]any{fileID, stamp.Tuple()})
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

var kindOrder = map[FileKind]int{
	KindCRAM:    0,
	KindBAM:     0,
	KindFASTQ:   1,
	KindGVCF:    2,
	KindVCF:     2,
	KindDFASTA:  3,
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

// SortPeople sorts people by case-insensitive display name then opaque ID,
// matching combine_library() in library_snapshot.py.
func SortPeople(people []LibraryPerson) {
	sort.Slice(people, func(i, j int) bool {
		na, nb := strings.ToLower(people[i].Name), strings.ToLower(people[j].Name)
		if na != nb {
			return na < nb
		}
		return people[i].ID < people[j].ID
	})
}
