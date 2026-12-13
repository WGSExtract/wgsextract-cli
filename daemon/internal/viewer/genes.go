package viewer

import (
	"context"
	"errors"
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
	maxGeneTableBytes int64 = 8 << 20 // 8 MiB
	maxGeneCount            = 100_000
	maxGeneSpan       int64 = 3_000_000
)

var geneContigRe = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)

// InstalledGenes reads and validates the installed offline gene-map TSV for the reference build.
// Matches installedViewerGenes in gui/app/web/src/server/viewer-genes.ts.
func InstalledGenes(ctx context.Context, fasta, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Genes, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return nil, err
	}
	return installedGenesWithMetadata(ctx, metadata, referenceRoot, checkOnlineOnly)
}

func installedGenesWithMetadata(ctx context.Context, metadata *RefMetadata, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Genes, error) {
	fileName := "gene-map"
	notice := func(code string) *Genes {
		return &Genes{
			Features: []Gene{},
			Notices:  []GeneNotice{{Code: code, FileName: fileName}},
		}
	}

	if metadata == nil {
		return notice("geneReferenceInvalid"), nil
	}
	if metadata.Build == "" {
		return notice("geneBuildUnsupported"), nil
	}
	fileName = "genes_" + metadata.Build + ".tsv"

	var (
		text      string
		foundFile bool
	)
	for _, dir := range []string{"downloads", "ref", "microarray"} {
		candidate := filepath.Join(referenceRoot, dir, fileName)
		vf, gerr := openGuardedViewerFile(ctx, candidate, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if gerr != nil {
			if errors.Is(gerr, confined.ErrOnlineOnly) || IsMissingViewerPath(gerr) {
				continue
			}
			return notice("geneMapInvalid"), nil
		}
		if !vf.meta.IsRegular || vf.meta.Size > maxGeneTableBytes {
			_ = vf.Close()
			return notice("geneMapInvalid"), nil
		}
		var raw []byte
		var rerr error
		scopeErr := dataless.WithoutRecall(func() error {
			raw, rerr = io.ReadAll(io.LimitReader(vf.file, maxGeneTableBytes+1))
			return nil
		})
		_ = vf.Close()
		if scopeErr != nil || rerr != nil || int64(len(raw)) > maxGeneTableBytes || !utf8.Valid(raw) {
			return notice("geneMapInvalid"), nil
		}
		text = string(raw)
		foundFile = true
		break
	}

	if !foundFile {
		return notice("geneMapMissing"), nil
	}
	if !strings.HasSuffix(text, "\n") {
		return notice("geneMapInvalid"), nil
	}
	normalized := strings.ReplaceAll(text, "\r\n", "\n")
	trimmed := strings.TrimRight(normalized, "\n")
	lines := strings.Split(trimmed, "\n")
	if len(lines) == 0 || lines[0] != "symbol\tchrom\tstart\tend" {
		return notice("geneMapInvalid"), nil
	}
	rows := lines[1:]
	if len(rows) > maxGeneCount {
		return notice("geneMapInvalid"), nil
	}

	features := make([]Gene, 0, len(rows))
	symbols := make(map[string]struct{}, len(rows))
	unmatched := false

	for _, line := range rows {
		cols := strings.Split(line, "\t")
		if len(cols) != 4 {
			return notice("geneMapInvalid"), nil
		}
		symbol, contig, rawStart, rawEnd := cols[0], cols[1], cols[2], cols[3]
		upper := strings.ToUpper(symbol)
		if !IsViewerGeneSymbol(symbol) || !geneContigRe.MatchString(contig) {
			return notice("geneMapInvalid"), nil
		}
		if _, dup := symbols[upper]; dup {
			return notice("geneMapInvalid"), nil
		}
		if !digitsOnlyRe.MatchString(rawStart) || !digitsOnlyRe.MatchString(rawEnd) {
			return notice("geneMapInvalid"), nil
		}
		start, err1 := strconv.ParseInt(rawStart, 10, 64)
		end, err2 := strconv.ParseInt(rawEnd, 10, 64)
		if err1 != nil || err2 != nil ||
			start < 1 || end < start ||
			start > MaxSafeJSInteger || end > MaxSafeJSInteger ||
			end-start > maxGeneSpan {
			return notice("geneMapInvalid"), nil
		}
		symbols[upper] = struct{}{}

		var matches []string
		for _, alias := range ContigAliases(contig) {
			if _, ok := metadata.Reference[alias]; ok {
				matches = append(matches, alias)
			}
		}
		if len(matches) != 1 {
			unmatched = true
			continue
		}
		chr := matches[0]
		if chr == "" || end > metadata.Reference[chr] {
			return notice("geneMapMismatch"), nil
		}
		features = append(features, Gene{
			Name:  upper,
			Chr:   chr,
			Start: start - 1,
			End:   end,
		})
	}

	if len(features) == 0 {
		return notice("geneMapMismatch"), nil
	}
	notices := []GeneNotice{}
	if unmatched {
		notices = append(notices, GeneNotice{Code: "geneContigsSkipped", FileName: fileName})
	}
	return &Genes{Features: features, Notices: notices}, nil
}
