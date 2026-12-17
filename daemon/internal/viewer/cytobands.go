package viewer

import (
	"context"
	"errors"
	"fmt"
	"io"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

const (
	maxCytobandTableBytes int64 = 1 << 20 // 1 MiB
	maxCytobandCount            = 10_000
	maxCytobandEnd        int64 = 1_000_000_000
)

var (
	cytobandChrRe   = regexp.MustCompile(`^chr(?:[1-9]|1\d|2[0-2]|X|Y)$`)
	cytobandNameRe  = regexp.MustCompile(`^[pq]\d{1,2}(?:\.\d{1,3})?$`)
	cytobandCoordRe = regexp.MustCompile(`^\d{1,10}$`)

	validCytobandStains = map[string]struct{}{
		"gneg":    {},
		"gpos25":  {},
		"gpos50":  {},
		"gpos75":  {},
		"gpos100": {},
		"acen":    {},
		"gvar":    {},
		"stalk":   {},
	}

	cytobandBuildLengths = map[string][]int64{
		"hg19": {
			249250621, 243199373, 198022430, 191154276, 180915260, 171115067,
			159138663, 146364022, 141213431, 135534747, 135006516, 133851895,
			115169878, 107349540, 102531392, 90354753, 81195210, 78077248,
			59128983, 63025520, 48129895, 51304566, 155270560, 59373566,
		},
		"hg38": {
			248956422, 242193529, 198295559, 190214555, 181538259, 170805979,
			159345973, 145138636, 138394717, 133797422, 135086622, 133275309,
			114364328, 107043718, 101991189, 90338345, 83257441, 80373285,
			58617616, 64444167, 46709983, 50818468, 156040895, 57227415,
		},
	}
)

// CytobandChromosomeLengths returns the 24 pinned UCSC chromosome lengths for hg19 or hg38.
func CytobandChromosomeLengths(build string) map[string]int64 {
	lengths, ok := cytobandBuildLengths[build]
	if !ok {
		return nil
	}
	out := make(map[string]int64, len(lengths))
	for i, length := range lengths {
		var chr string
		switch {
		case i < 22:
			chr = fmt.Sprintf("chr%d", i+1)
		case i == 22:
			chr = "chrX"
		default:
			chr = "chrY"
		}
		out[chr] = length
	}
	return out
}

// InstalledCytobands reads and validates the installed offline cytoband ideogram TSV.
// Matches installedViewerCytobands in gui/app/web/src/server/viewer-cytobands.ts.
func InstalledCytobands(ctx context.Context, fasta, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Cytobands, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return nil, err
	}
	return installedCytobandsWithMetadata(ctx, metadata, referenceRoot, checkOnlineOnly)
}

func installedCytobandsWithMetadata(ctx context.Context, metadata *RefMetadata, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Cytobands, error) {
	fileName := "cytobands"
	installCmd := func(build string) string {
		return fmt.Sprintf("wgsextract ref cytobands --build %s --ref %s --download", build, ShellQuote(referenceRoot))
	}
	command := installCmd("hg38")
	notice := func(code string) *Cytobands {
		return &Cytobands{
			Features: []Cytoband{},
			Notices:  []CytobandNotice{{Code: code, FileName: fileName, Command: command}},
		}
	}

	if metadata == nil {
		return notice("cytobandReferenceInvalid"), nil
	}
	if metadata.Build == "" {
		return notice("cytobandBuildUnsupported"), nil
	}
	fileName = "cytobands_" + metadata.Build + ".tsv"
	command = installCmd(metadata.Build)

	var (
		text      string
		foundFile bool
	)
	for _, dir := range []string{"downloads", "ref"} {
		candidate := filepath.Join(referenceRoot, dir, fileName)
		vf, gerr := openGuardedViewerFile(ctx, candidate, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if gerr != nil {
			if errors.Is(gerr, confined.ErrOnlineOnly) || IsMissingViewerPath(gerr) {
				continue
			}
			return notice("cytobandInvalid"), nil
		}
		if !vf.meta.IsRegular || vf.meta.Size > maxCytobandTableBytes {
			_ = vf.Close()
			return notice("cytobandInvalid"), nil
		}
		var raw []byte
		var rerr error
		scopeErr := dataless.WithoutRecall(func() error {
			raw, rerr = io.ReadAll(io.LimitReader(vf.file, maxCytobandTableBytes+1))
			return nil
		})
		_ = vf.Close()
		if scopeErr != nil || rerr != nil || int64(len(raw)) > maxCytobandTableBytes || !utf8.Valid(raw) {
			return notice("cytobandInvalid"), nil
		}
		text = string(raw)
		foundFile = true
		break
	}

	if !foundFile {
		return notice("cytobandMissing"), nil
	}
	if !strings.HasSuffix(text, "\n") {
		return notice("cytobandInvalid"), nil
	}

	normalized := strings.ReplaceAll(text, "\r\n", "\n")
	lines := strings.Split(normalized[:len(normalized)-1], "\n")
	bands := make([]Cytoband, 0, len(lines))
	ends := make(map[string]int64, 24)
	seenNames := make(map[string]struct{}, len(lines))

	for _, line := range lines {
		cols := strings.Split(line, "\t")
		if len(cols) != 5 {
			return notice("cytobandInvalid"), nil
		}
		chr, rawStart, rawEnd, name, gieStain := cols[0], cols[1], cols[2], cols[3], cols[4]
		if !cytobandChrRe.MatchString(chr) || !cytobandNameRe.MatchString(name) {
			return notice("cytobandInvalid"), nil
		}
		if _, ok := validCytobandStains[gieStain]; !ok {
			return notice("cytobandInvalid"), nil
		}
		if !cytobandCoordRe.MatchString(rawStart) || !cytobandCoordRe.MatchString(rawEnd) {
			return notice("cytobandInvalid"), nil
		}
		start, err1 := strconv.ParseInt(rawStart, 10, 64)
		end, err2 := strconv.ParseInt(rawEnd, 10, 64)
		if err1 != nil || err2 != nil || start != ends[chr] || end <= start || end > maxCytobandEnd {
			return notice("cytobandInvalid"), nil
		}
		key := chr + ":" + name
		if _, dup := seenNames[key]; dup || len(bands) >= maxCytobandCount {
			return notice("cytobandInvalid"), nil
		}
		seenNames[key] = struct{}{}
		ends[chr] = end
		bands = append(bands, Cytoband{
			Chr:      chr,
			Start:    start,
			End:      end,
			Name:     name,
			GieStain: gieStain,
		})
	}

	expectedLengths := CytobandChromosomeLengths(metadata.Build)
	if len(ends) != 24 {
		return notice("cytobandInvalid"), nil
	}
	for chr, expected := range expectedLengths {
		if ends[chr] != expected {
			return notice("cytobandInvalid"), nil
		}
	}

	features := make([]Cytoband, 0, len(bands))
	skipped := false
	for _, band := range bands {
		var matches []string
		for _, alias := range ContigAliases(band.Chr) {
			if _, ok := metadata.Reference[alias]; ok {
				matches = append(matches, alias)
			}
		}
		if len(matches) != 1 || matches[0] == "" {
			skipped = true
			continue
		}
		chr := matches[0]
		if ends[band.Chr] != metadata.Reference[chr] {
			return notice("cytobandMismatch"), nil
		}
		band.Chr = chr
		features = append(features, band)
	}
	if len(features) == 0 {
		return notice("cytobandMismatch"), nil
	}
	notices := []CytobandNotice{}
	if skipped {
		notices = append(notices, CytobandNotice{Code: "cytobandContigsSkipped", FileName: fileName, Command: command})
	}
	return &Cytobands{Features: features, Notices: notices}, nil
}
