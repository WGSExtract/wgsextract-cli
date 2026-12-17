package viewer

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

// InstalledTranscripts discovers and validates the installed RefSeq BED12 transcript model track.
// Matches installedViewerTranscripts in gui/app/web/src/server/viewer-transcripts.ts.
func InstalledTranscripts(ctx context.Context, fasta, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Transcripts, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return nil, err
	}
	return installedTranscriptsWithMetadata(ctx, metadata, referenceRoot, checkOnlineOnly)
}

func installedTranscriptsWithMetadata(ctx context.Context, metadata *RefMetadata, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Transcripts, error) {
	command := fmt.Sprintf("wgsextract data get gene-map --ref %s", ShellQuote(referenceRoot))
	fileName := "transcripts"
	notice := func(code string) *Transcripts {
		return &Transcripts{
			Notices: []TranscriptNotice{{Code: code, FileName: fileName, Command: command}},
		}
	}

	if metadata == nil || metadata.Build == "" {
		return notice("transcriptsBuildUnsupported"), nil
	}
	fileName = "transcripts_" + metadata.Build + ".bed.gz"

	var (
		dataVF  *verifiedFile
		indexVF *verifiedFile
	)
	for _, folder := range []string{"downloads", "ref"} {
		candidate := filepath.Join(referenceRoot, folder, fileName)
		dvf, cerr := openGuardedViewerFile(ctx, candidate, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if cerr != nil {
			if errors.Is(cerr, confined.ErrOnlineOnly) || IsMissingViewerPath(cerr) {
				continue
			}
			return notice("transcriptsInvalid"), nil
		}
		ivf, ierr := openGuardedViewerFile(ctx, candidate+".tbi", []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if ierr != nil {
			_ = dvf.Close()
			if errors.Is(ierr, confined.ErrOnlineOnly) || IsMissingViewerPath(ierr) {
				continue
			}
			return notice("transcriptsInvalid"), nil
		}
		dataVF = dvf
		indexVF = ivf
		break
	}
	if dataVF == nil || indexVF == nil {
		return notice("transcriptsMissing"), nil
	}
	defer dataVF.Close()
	defer indexVF.Close()

	contigs, err := TabixContigsFromFile(indexVF.file, indexVF.meta.Size, dataVF.meta.Size, TabixPresetBed)
	if err != nil {
		return notice("transcriptsInvalid"), nil
	}
	matched := false
	for _, contig := range contigs {
		for _, alias := range ContigAliases(contig) {
			if _, ok := metadata.Reference[alias]; ok {
				matched = true
				break
			}
		}
		if matched {
			break
		}
	}
	if !matched {
		return notice("transcriptsMismatch"), nil
	}
	return &Transcripts{
		URL:      dataVF.canonical,
		IndexURL: indexVF.canonical,
		Notices:  []TranscriptNotice{},
	}, nil
}
