package viewer

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
)

// InstalledTranscripts discovers and validates the installed RefSeq BED12 transcript model track.
// Matches installedViewerTranscripts in gui/app/web/src/server/viewer-transcripts.ts.
func InstalledTranscripts(ctx context.Context, fasta, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*Transcripts, error) {
	command := fmt.Sprintf("wgsextract ref gene-map --ref %s", ShellQuote(referenceRoot))
	fileName := "transcripts"
	notice := func(code string) *Transcripts {
		return &Transcripts{
			Notices: []TranscriptNotice{{Code: code, FileName: fileName, Command: command}},
		}
	}

	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return nil, err
	}
	if metadata == nil || metadata.Build == "" {
		return notice("transcriptsBuildUnsupported"), nil
	}
	fileName = "transcripts_" + metadata.Build + ".bed.gz"

	var file string
	for _, folder := range []string{"downloads", "ref"} {
		candidate := filepath.Join(referenceRoot, folder, fileName)
		canonical, cerr := GuardedViewerPath(candidate, []string{referenceRoot})
		if cerr != nil {
			if !IsMissingViewerPath(cerr) {
				return notice("transcriptsInvalid"), nil
			}
			continue
		}
		canonicalIndex, ierr := GuardedViewerPath(candidate+".tbi", []string{referenceRoot})
		if ierr != nil {
			if !IsMissingViewerPath(ierr) {
				return notice("transcriptsInvalid"), nil
			}
			continue
		}
		if checkOnlineOnly != nil {
			onlineData, err1 := checkOnlineOnly(ctx, canonical)
			onlineIdx, err2 := checkOnlineOnly(ctx, canonicalIndex)
			if err1 != nil || onlineData || err2 != nil || onlineIdx {
				continue
			}
		}
		file = candidate
		break
	}
	if file == "" {
		return notice("transcriptsMissing"), nil
	}

	index := file + ".tbi"
	st, err := os.Stat(file)
	if err != nil {
		return notice("transcriptsInvalid"), nil
	}
	contigs, err := TabixContigs(index, st.Size(), TabixPresetBed)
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
		URL:      file,
		IndexURL: index,
		Notices:  []TranscriptNotice{},
	}, nil
}
