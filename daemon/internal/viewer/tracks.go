package viewer

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

var (
	bigWigExtRe     = regexp.MustCompile(`(?i)\.(bw|bigwig)$`)
	bedExtRe        = regexp.MustCompile(`(?i)\.bed(\.gz)?$`)
	bedGraphExtRe   = regexp.MustCompile(`(?i)\.bedgraph(\.gz)?$`)
	compressedExtRe = regexp.MustCompile(`(?i)\.(gz|bgz|zip|bz2|xz)$`)
)

// SupplementalTracks validates and prepares user-supplied BED, bedGraph, and bigWig overlay tracks.
// Matches supplementalViewerTracks in gui/app/web/src/server/viewer-tracks.ts.
func SupplementalTracks(
	ctx context.Context,
	paths []string,
	fasta string,
	expandPath func(string) string,
	checkOnlineOnly OnlineOnlyFunc,
) ([]Track, error) {
	if len(paths) == 0 {
		return nil, nil
	}
	rawFAI, err := os.ReadFile(fasta + ".fai")
	if err != nil {
		return nil, err
	}
	reference := make(map[string]int64)
	for _, line := range strings.Split(strings.ReplaceAll(strings.TrimSpace(string(rawFAI)), "\r\n", "\n"), "\n") {
		cols := strings.Split(line, "\t")
		if len(cols) >= 2 {
			if n, perr := strconv.ParseInt(cols[1], 10, 64); perr == nil {
				reference[cols[0]] = n
			}
		}
	}

	tracks := make([]Track, 0, len(paths))
	for _, requested := range paths {
		file := requested
		if expandPath != nil {
			file = expandPath(requested)
		}
		name := filepath.Base(file)
		canonical, err := LocalViewerPath(file)
		if err != nil {
			if IsMissingViewerPath(err) {
				return nil, &FileError{Code: "trackMissing", FileName: name}
			}
			return nil, err
		}
		if checkOnlineOnly != nil {
			online, oerr := checkOnlineOnly(ctx, canonical)
			if oerr != nil || online {
				return nil, &FileError{Code: "trackOnlineOnly", FileName: name}
			}
		}
		lower := strings.ToLower(name)
		var format string
		switch {
		case bigWigExtRe.MatchString(lower):
			format = "bigwig"
		case bedExtRe.MatchString(lower):
			format = "bed"
		case bedGraphExtRe.MatchString(lower):
			format = "bedgraph"
		default:
			if compressedExtRe.MatchString(lower) {
				return nil, &FileError{Code: "trackCompression", FileName: name}
			}
			return nil, &FileError{Code: "trackUnsupported", FileName: name}
		}

		var index string
		if strings.HasSuffix(lower, ".gz") {
			for _, candidate := range []string{file + ".tbi", file + ".csi"} {
				st, serr := os.Stat(candidate)
				if serr == nil && st.Mode().IsRegular() {
					index = candidate
					break
				}
				if serr != nil && !IsMissingViewerPath(serr) {
					return nil, serr
				}
			}
			if index == "" {
				return nil, &FileError{Code: "trackIndexMissing", FileName: name}
			}
			canonicalIndex, ierr := LocalViewerPath(index)
			if ierr != nil {
				return nil, ierr
			}
			if checkOnlineOnly != nil {
				online, oerr := checkOnlineOnly(ctx, canonicalIndex)
				if oerr != nil || online {
					return nil, &FileError{Code: "trackOnlineOnly", FileName: filepath.Base(index)}
				}
			}
		}

		if err := ValidateViewerTrack(file, format, index, reference); err != nil {
			if fe, ok := err.(*FileError); ok {
				return nil, &FileError{Code: fe.Code, FileName: name}
			}
			return nil, err
		}

		trackType := "wig"
		if format == "bed" {
			trackType = "annotation"
		}
		tr := Track{
			Name:     EscapeTrackName(name),
			Type:     trackType,
			Format:   format,
			URL:      file,
			IndexURL: index,
			Indexed:  index != "" || format == "bigwig",
		}
		if format == "bedgraph" && index != "" {
			refCopy := make(map[string]int64, len(reference))
			for k, v := range reference {
				refCopy[k] = v
			}
			tr.ReferenceLengths = refCopy
		}
		tracks = append(tracks, tr)
	}
	return tracks, nil
}
