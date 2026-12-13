package viewer

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strconv"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	rcrsLength      int64 = 16569
	maxFAISizeBytes int64 = 32 << 20 // 32 MiB bounded FASTA index read cap
	maxFAIContigs         = 500_000
	maxFAILineBytes       = 64 << 10 // 64 KiB max single .fai line
)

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

// ReferenceMetadata reads <fasta>.fai through a verified nonblocking regular-file handle
// and identifies the reference contig dictionary and build strictly by sequence lengths
// (never filenames), matching viewer-reference-metadata.ts.
func ReferenceMetadata(fasta string) (*RefMetadata, error) {
	vf, err := openLocalViewerFile(context.Background(), fasta+".fai", nil, false, false, nil)
	if err != nil {
		return nil, err
	}
	defer vf.Close()
	return parseReferenceMetadataFromFile(vf.file, vf.meta.Size, false)
}

func readBoundedLine(br *bufio.Reader, maxLen int, totalBytes *int64, maxTotal int64) (string, bool, error) {
	var buf []byte
	for {
		chunk, err := br.ReadSlice('\n')
		*totalBytes += int64(len(chunk))
		if *totalBytes > maxTotal {
			return "", false, errors.New("oversized fasta index")
		}
		if len(buf)+len(chunk) > maxLen {
			return "", false, errors.New("oversized fasta index line")
		}
		if err == nil {
			if len(buf) == 0 {
				return string(chunk), false, nil
			}
			buf = append(buf, chunk...)
			return string(buf), false, nil
		}
		if errors.Is(err, bufio.ErrBufferFull) {
			buf = append(buf, chunk...)
			continue
		}
		if errors.Is(err, io.EOF) {
			if len(buf) == 0 && len(chunk) == 0 {
				return "", true, nil
			}
			buf = append(buf, chunk...)
			return string(buf), true, nil
		}
		return "", false, err
	}
}

func parseReferenceMetadataFromFile(f *os.File, size int64, allowRecall bool) (*RefMetadata, error) {
	if size < 0 || size > maxFAISizeBytes {
		return nil, errors.New("oversized fasta index")
	}
	var result *RefMetadata
	var parseErr error
	work := func() error {
		if _, err := f.Seek(0, io.SeekStart); err != nil {
			parseErr = err
			return nil
		}
		br := bufio.NewReaderSize(io.LimitReader(f, maxFAISizeBytes+1), 32<<10)
		ref := make(map[string]int64)
		var totalBytes int64
		started := false
		sawBlankAfterContent := false

		for {
			line, eof, rerr := readBoundedLine(br, maxFAILineBytes, &totalBytes, maxFAISizeBytes)
			if rerr != nil {
				parseErr = rerr
				return nil
			}
			if line != "" {
				line = strings.TrimSuffix(line, "\n")
				line = strings.TrimSuffix(line, "\r")
				if strings.TrimSpace(line) == "" {
					if started {
						sawBlankAfterContent = true
					}
				} else {
					if sawBlankAfterContent {
						result = nil
						return nil
					}
					if !started {
						started = true
						line = strings.TrimLeft(line, " \t")
					}
					tab1 := strings.IndexByte(line, '\t')
					if tab1 <= 0 {
						result = nil
						return nil
					}
					name := line[:tab1]
					rest := line[tab1+1:]
					rawLen := rest
					if tab2 := strings.IndexByte(rest, '\t'); tab2 >= 0 {
						rawLen = rest[:tab2]
					}
					if name == "" || !digitsOnlyRe.MatchString(rawLen) {
						result = nil
						return nil
					}
					length, perr := strconv.ParseInt(rawLen, 10, 64)
					if perr != nil || length < 1 || length > MaxSafeJSInteger {
						result = nil
						return nil
					}
					if _, dup := ref[name]; dup {
						result = nil
						return nil
					}
					if len(ref) >= maxFAIContigs {
						parseErr = errors.New("too many contigs in fasta index")
						return nil
					}
					ref[name] = length
				}
			}
			if eof {
				break
			}
		}

		if len(ref) == 0 {
			result = nil
			return nil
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
		result = &RefMetadata{
			Reference: ref,
			Build:     build,
		}
		return nil
	}

	var scopeErr error
	if allowRecall {
		scopeErr = dataless.WithMaterialization(work)
	} else {
		scopeErr = dataless.WithoutRecall(work)
	}
	if scopeErr != nil {
		return nil, scopeErr
	}
	if parseErr != nil {
		return nil, parseErr
	}
	return result, nil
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
