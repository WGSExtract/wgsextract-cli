package viewer

import (
	"context"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
)

const (
	// TokenHeader is the scoped, viewer-only HTTP header carrying a session's byte-read credential.
	TokenHeader = "X-GFC-Viewer-Token"
	// MaxSafeJSInteger matches Number.MAX_SAFE_INTEGER (2^53 - 1) for parity with JS checks.
	MaxSafeJSInteger int64 = 9007199254740991
	// RCRSContig is the pseudo-contig for Haplogrep's rCRS mtDNA positions.
	RCRSContig = "rCRS"
	// MaxApprovedOnlineOnly caps online-only paths approved per viewer open request.
	MaxApprovedOnlineOnly = 64
	// MaxPathLength matches the 4096-byte path cap across viewer routes.
	MaxPathLength = 4096
)

var (
	locusRe      = regexp.MustCompile(`^([A-Za-z0-9_.-]+):([\d,]+)-([\d,]+)$`)
	geneSymbolRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_./-]{0,63}$`)
	rsidQueryRe  = regexp.MustCompile(`(?i)^rs(\d+)$`)
	viewerTrkRe  = regexp.MustCompile(`(?i)\.(bam|cram|(g\.?vcf|vcf)\.(gz|bgz)|(cfa|bfa)(\.(gz|bgz))?)$`)
	bamOrCramRe  = regexp.MustCompile(`(?i)\.(bam|cram)$`)
	vcfBgzipRe   = regexp.MustCompile(`(?i)\.(g\.?vcf|vcf)\.(gz|bgz)$`)
	cfastaFileRe = regexp.MustCompile(`(?i)\.(cfa|bfa)(\.(gz|bgz))?$`)
	fastaFileRe  = regexp.MustCompile(`(?i)\.(fa|fasta|fna)(\.gz)?$`)
)

// OnlineOnlyFunc checks whether filePath is an unhydrated cloud placeholder without opening it.
type OnlineOnlyFunc func(ctx context.Context, filePath string) (bool, error)

// FileError carries a structured viewer problem code and optional file name.
type FileError struct {
	Code     string
	FileName string
}

func (e *FileError) Error() string {
	if e.FileName != "" {
		return fmt.Sprintf("%s: %s", e.Code, e.FileName)
	}
	return e.Code
}

// Reference describes the FASTA reference track returned in a viewer session.
type Reference struct {
	ID                 string            `json:"id"`
	Name               string            `json:"name"`
	FastaURL           string            `json:"fastaURL"`
	IndexURL           string            `json:"indexURL"`
	CompressedIndexURL string            `json:"compressedIndexURL,omitempty"`
	Headers            map[string]string `json:"headers,omitempty"`
	WholeGenomeView    bool              `json:"wholeGenomeView"`
}

// Track describes a single alignment, variant, annotation, wig, or cfasta track in a viewer session.
type Track struct {
	Name               string            `json:"name"`
	Type               string            `json:"type"`
	Format             string            `json:"format"`
	URL                string            `json:"url"`
	IndexURL           string            `json:"indexURL,omitempty"`
	CompressedIndexURL string            `json:"compressedIndexURL,omitempty"`
	Headers            map[string]string `json:"headers,omitempty"`
	Indexed            bool              `json:"indexed"`
	ReferenceLengths   map[string]int64  `json:"referenceLengths,omitempty"`
}

// TranscriptNotice reports why installed transcript models are unavailable.
type TranscriptNotice struct {
	Code     string `json:"code"`
	FileName string `json:"fileName"`
	Command  string `json:"command"`
}

// Transcripts describes the optional installed RefSeq BED12 transcript track.
type Transcripts struct {
	URL      string             `json:"url,omitempty"`
	IndexURL string             `json:"indexURL,omitempty"`
	Headers  map[string]string  `json:"headers,omitempty"`
	Notices  []TranscriptNotice `json:"notices"`
}

// Gene is one 0-based half-open gene span for offline navigation and rendering.
type Gene struct {
	Name  string `json:"name"`
	Chr   string `json:"chr"`
	Start int64  `json:"start"`
	End   int64  `json:"end"`
}

// GeneNotice reports why gene search/tracks are absent or partially loaded.
type GeneNotice struct {
	Code     string `json:"code"`
	FileName string `json:"fileName"`
}

// Genes bundles loaded gene spans and notices.
type Genes struct {
	Features []Gene       `json:"features"`
	Notices  []GeneNotice `json:"notices"`
}

// Cytoband is one 0-based half-open ideogram band record.
type Cytoband struct {
	Chr      string `json:"chr"`
	Start    int64  `json:"start"`
	End      int64  `json:"end"`
	Name     string `json:"name"`
	GieStain string `json:"gieStain"`
}

// CytobandNotice reports why cytoband ideograms are absent or partially loaded.
type CytobandNotice struct {
	Code     string `json:"code"`
	FileName string `json:"fileName"`
	Command  string `json:"command"`
}

// Cytobands bundles loaded cytoband bands and notices.
type Cytobands struct {
	Features []Cytoband       `json:"features"`
	Notices  []CytobandNotice `json:"notices"`
}

// RsidNotice reports why offline rsID lookup is unavailable.
type RsidNotice struct {
	Code     string `json:"code"`
	FileName string `json:"fileName"`
	Build    string `json:"build"`
}

// RsidStatus describes offline dbSNP rsID lookup availability for a session.
type RsidStatus struct {
	Available bool         `json:"available"`
	FileName  string       `json:"fileName"`
	Build     string       `json:"build,omitempty"`
	Notices   []RsidNotice `json:"notices"`
}

// RsidLookupResult is returned by POST /api/viewer/rsid.
type RsidLookupResult struct {
	Locus   string `json:"locus,omitempty"`
	Rsid    string `json:"rsid,omitempty"`
	Problem string `json:"problem,omitempty"`
}

// Files groups all reference, tracks, and optional annotation metadata for a viewer session.
type Files struct {
	Reference   Reference    `json:"reference"`
	Tracks      []Track      `json:"tracks"`
	Genes       *Genes       `json:"genes,omitempty"`
	Cytobands   *Cytobands   `json:"cytobands,omitempty"`
	Transcripts *Transcripts `json:"transcripts,omitempty"`
	Rsids       *RsidStatus  `json:"rsids,omitempty"`
}

// Session is the typed response returned when a local or remote viewer opens successfully.
type Session struct {
	ID    string `json:"id"`
	Locus string `json:"locus"`
	Files Files  `json:"files"`
}

// ProblemResult is the typed response returned when opening a viewer reports a user-actionable problem.
type ProblemResult struct {
	Problem         string   `json:"problem"`
	FileName        string   `json:"fileName,omitempty"`
	OnlineOnlyPaths []string `json:"onlineOnlyPaths,omitempty"`
}

// OpenResult holds either an opened Session or a ProblemResult (never both).
type OpenResult struct {
	Session *Session
	Problem *ProblemResult
}

// TrackCheckEntry reports preflight status for one file in POST /api/viewer/check.
type TrackCheckEntry struct {
	OK       bool   `json:"ok,omitempty"`
	Problem  string `json:"problem,omitempty"`
	FileName string `json:"fileName,omitempty"`
}

// TrackCheckResponse is the typed response for POST /api/viewer/check.
type TrackCheckResponse struct {
	Tracks map[string]TrackCheckEntry `json:"tracks"`
}

// RemoteStatus is the public remote-viewer connection status (never includes bearer tokens).
type RemoteStatus struct {
	ID          string `json:"id,omitempty"`
	Destination string `json:"destination,omitempty"`
}

// ByteRead records one completed local viewer byte-range read for test/audit hooks.
type ByteRead struct {
	FileID string
	Start  int64
	Bytes  int64
}

// IsViewerBuild reports whether build is "hg19" or "hg38".
func IsViewerBuild(build string) bool {
	return build == "hg19" || build == "hg38"
}

// IsViewerGeneSymbol reports whether value is a syntactically valid offline gene symbol.
func IsViewerGeneSymbol(value string) bool {
	return geneSymbolRe.MatchString(value)
}

// IsViewerTrack reports whether filePath has a supported alignment or indexed VCF extension.
func IsViewerTrack(filePath string) bool {
	return viewerTrkRe.MatchString(filePath)
}

// IsAlignmentTrack reports whether filePath ends with .bam or .cram.
func IsAlignmentTrack(filePath string) bool {
	return bamOrCramRe.MatchString(filePath)
}

// LocalViewerLocus validates and normalizes an explicit coordinate locus ("contig:start-end").
// It matches localViewerLocus in gui/app/shared/genome-viewer.ts.
func LocalViewerLocus(value string) (string, error) {
	m := locusRe.FindStringSubmatch(strings.TrimSpace(value))
	if m == nil {
		return "", &FileError{Code: "invalidLocus"}
	}
	startStr := strings.ReplaceAll(m[2], ",", "")
	endStr := strings.ReplaceAll(m[3], ",", "")
	start, err1 := strconv.ParseInt(startStr, 10, 64)
	end, err2 := strconv.ParseInt(endStr, 10, 64)
	if err1 != nil || err2 != nil ||
		start < 1 || end < start ||
		start > MaxSafeJSInteger || end > MaxSafeJSInteger {
		return "", &FileError{Code: "invalidLocus"}
	}
	return fmt.Sprintf("%s:%d-%d", m[1], start, end), nil
}

// EscapeTrackName HTML-entity escapes special characters in a track display name,
// matching trackName in gui/app/shared/genome-viewer.ts.
func EscapeTrackName(name string) string {
	var b strings.Builder
	b.Grow(len(name))
	for i := 0; i < len(name); i++ {
		switch name[i] {
		case '&', '<', '>', '"', '\'':
			fmt.Fprintf(&b, "&#%d;", name[i])
		default:
			b.WriteByte(name[i])
		}
	}
	return b.String()
}

// ShellQuote quotes a path using POSIX single-quoting matching shellQuote in gui/app/shared/rendering.ts.
func ShellQuote(value string) string {
	if value == "" {
		return "''"
	}
	safe := true
	for i := 0; i < len(value); i++ {
		c := value[i]
		isSafe := (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '_' || c == '@' || c == '%' || c == '+' || c == '=' || c == ':' || c == ',' || c == '.' || c == '/' || c == '-'
		if !isSafe {
			safe = false
			break
		}
	}
	if safe {
		return value
	}
	return "'" + strings.ReplaceAll(value, "'", `'\''`) + "'"
}

func isSafeJSFloat(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0)
}
