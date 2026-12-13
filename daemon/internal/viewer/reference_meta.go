package viewer

import (
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
)

const rcrsLength int64 = 16569

var (
	digitsOnlyRe     = regexp.MustCompile(`^\d+$`)
	primaryContigRe  = regexp.MustCompile(`^(?:[1-9]|1\d|2[0-2]|X|Y)$`)
	refLocusParseRe  = regexp.MustCompile(`^(.+):(\d+)-(\d+)$`)
	chr1BuildLengths = map[int64]string{
		249250621: "hg19",
		248956422: "hg38",
	}
)

// RefMetadata holds parsed FASTA index (.fai) contig lengths and detected assembly build.
type RefMetadata struct {
	Reference map[string]int64
	Build     string
}

// ReferenceMetadata reads <fasta>.fai and identifies the reference contig dictionary and build
// strictly by sequence lengths (never filenames), matching viewer-reference-metadata.ts.
func ReferenceMetadata(fasta string) (*RefMetadata, error) {
	raw, err := os.ReadFile(fasta + ".fai")
	if err != nil {
		return nil, err
	}
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" {
		return nil, nil
	}
	lines := strings.Split(strings.ReplaceAll(trimmed, "\r\n", "\n"), "\n")
	ref := make(map[string]int64, len(lines))
	for _, line := range lines {
		cols := strings.Split(line, "\t")
		var name, rawLen string
		if len(cols) >= 1 {
			name = cols[0]
		}
		if len(cols) >= 2 {
			rawLen = cols[1]
		}
		if name == "" || !digitsOnlyRe.MatchString(rawLen) {
			return nil, nil
		}
		length, perr := strconv.ParseInt(rawLen, 10, 64)
		if perr != nil || length < 1 || length > MaxSafeJSInteger {
			return nil, nil
		}
		if _, dup := ref[name]; dup {
			return nil, nil
		}
		ref[name] = length
	}

	var chr1Matches []int64
	for name, length := range ref {
		if name == "chr1" || name == "1" {
			chr1Matches = append(chr1Matches, length)
		}
	}
	build := ""
	if len(chr1Matches) == 1 {
		build = chr1BuildLengths[chr1Matches[0]]
	}
	return &RefMetadata{
		Reference: ref,
		Build:     build,
	}, nil
}

// ContigAliases returns all equivalent chr/no-chr and mitochondrial spellings for contig.
func ContigAliases(contig string) []string {
	primary := strings.TrimPrefix(contig, "chr")
	if primary == "M" || primary == "MT" {
		return []string{"chrM", "M", "MT", "chrMT"}
	}
	if primaryContigRe.MatchString(primary) {
		return []string{primary, "chr" + primary}
	}
	return []string{contig}
}

// ReferenceLocus maps a requested locus to the matched reference's contig naming,
// clips end to the contig length, and enforces 16,569 bp rCRS validation for rCRS: loci.
func ReferenceLocus(locus string, reference map[string]int64) (mapped string, problem string) {
	m := refLocusParseRe.FindStringSubmatch(locus)
	if m == nil {
		return "", "locusNotFound"
	}
	requested, rawStart, rawEnd := m[1], m[2], m[3]
	rcrs := strings.EqualFold(requested, RCRSContig)

	var names []string
	if _, ok := reference[requested]; ok && !rcrs {
		names = []string{requested}
	} else {
		source := requested
		if rcrs {
			source = "chrM"
		}
		seen := make(map[string]struct{}, 4)
		for _, alias := range ContigAliases(source) {
			if _, dup := seen[alias]; dup {
				continue
			}
			seen[alias] = struct{}{}
			if _, ok := reference[alias]; ok {
				names = append(names, alias)
			}
		}
	}
	if len(names) != 1 || names[0] == "" {
		return "", "locusNotFound"
	}
	contig := names[0]
	length := reference[contig]
	if rcrs && length != rcrsLength {
		return "", "mitoNotRcrs"
	}
	start, err1 := strconv.ParseInt(rawStart, 10, 64)
	end, err2 := strconv.ParseInt(rawEnd, 10, 64)
	if err1 != nil || err2 != nil || start > length {
		return "", "locusNotFound"
	}
	if end > length {
		end = length
	}
	return fmt.Sprintf("%s:%d-%d", contig, start, end), ""
}
