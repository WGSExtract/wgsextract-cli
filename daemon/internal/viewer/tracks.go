package viewer

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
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
	metadata, err := ReferenceMetadata(fasta)
	if err != nil {
		return nil, err
	}
	var reference map[string]int64
	if metadata != nil {
		reference = metadata.Reference
	}
	return supplementalTracksWithReference(ctx, paths, reference, expandPath, checkOnlineOnly)
}

func supplementalTracksWithReference(
	ctx context.Context,
	paths []string,
	reference map[string]int64,
	expandPath func(string) string,
	checkOnlineOnly OnlineOnlyFunc,
) ([]Track, error) {
	if len(paths) == 0 {
		return nil, nil
	}
	if reference == nil {
		reference = map[string]int64{}
	}

	tracks := make([]Track, 0, len(paths))
	for _, requested := range paths {
		file := requested
		if expandPath != nil {
			file = expandPath(requested)
		}
		name := filepath.Base(file)
		dataVF, err := openLocalViewerFile(ctx, file, nil, false, false, checkOnlineOnly)
		if err != nil {
			if errors.Is(err, confined.ErrOnlineOnly) {
				return nil, &FileError{Code: "trackOnlineOnly", FileName: name}
			}
			if IsMissingViewerPath(err) {
				return nil, &FileError{Code: "trackMissing", FileName: name}
			}
			return nil, err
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
		case vcfBgzipRe.MatchString(lower):
			format = "vcf"
		case cfastaFileRe.MatchString(lower):
			if strings.HasSuffix(lower, ".bfa") || strings.HasSuffix(lower, ".bfa.gz") {
				format = "bfa"
			} else {
				format = "cfasta"
			}
		default:
			_ = dataVF.Close()
			if compressedExtRe.MatchString(lower) {
				return nil, &FileError{Code: "trackCompression", FileName: name}
			}
			return nil, &FileError{Code: "trackUnsupported", FileName: name}
		}

		var indexVF *verifiedFile
		var gziVF *verifiedFile
		if format == "cfasta" || format == "bfa" {
			if format == "cfasta" {
				ivf, ierr := openLocalViewerFile(ctx, file+".fai", nil, false, false, checkOnlineOnly)
				if ierr != nil {
					_ = dataVF.Close()
					if errors.Is(ierr, confined.ErrOnlineOnly) {
						return nil, &FileError{Code: "trackOnlineOnly", FileName: name + ".fai"}
					}
					if IsMissingViewerPath(ierr) {
						return nil, &FileError{Code: "trackIndexMissing", FileName: name}
					}
					return nil, ierr
				}
				indexVF = ivf
			}
			if strings.HasSuffix(lower, ".gz") {
				gvf, gerr := openLocalViewerFile(ctx, file+".gzi", nil, false, false, checkOnlineOnly)
				if gerr != nil {
					_ = dataVF.Close()
					if indexVF != nil {
						_ = indexVF.Close()
					}
					if errors.Is(gerr, confined.ErrOnlineOnly) {
						return nil, &FileError{Code: "trackOnlineOnly", FileName: name + ".gzi"}
					}
					if IsMissingViewerPath(gerr) {
						return nil, &FileError{Code: "trackIndexMissing", FileName: name}
					}
					return nil, gerr
				}
				gziVF = gvf
			}
		} else if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			for _, candidate := range []string{file + ".tbi", file + ".csi"} {
				ivf, ierr := openLocalViewerFile(ctx, candidate, nil, false, false, checkOnlineOnly)
				if ierr == nil {
					indexVF = ivf
					break
				}
				if errors.Is(ierr, confined.ErrOnlineOnly) {
					_ = dataVF.Close()
					return nil, &FileError{Code: "trackOnlineOnly", FileName: filepath.Base(candidate)}
				}
				if IsMissingViewerPath(ierr) {
					continue
				}
				_ = dataVF.Close()
				return nil, ierr
			}
			if indexVF == nil {
				_ = dataVF.Close()
				return nil, &FileError{Code: "trackIndexMissing", FileName: name}
			}
		}

		var idxFile *os.File
		var idxSize int64
		var idxCanonical string
		var gziCanonical string
		if indexVF != nil {
			idxFile = indexVF.file
			idxSize = indexVF.meta.Size
			idxCanonical = indexVF.canonical
		}
		if gziVF != nil {
			gziCanonical = gziVF.canonical
		}
		var verr error
		if format != "vcf" && format != "cfasta" && format != "bfa" {
			verr = ValidateViewerTrackHandles(dataVF.file, dataVF.meta.Size, format, idxFile, idxSize, reference)
		}
		_ = dataVF.Close()
		if indexVF != nil {
			_ = indexVF.Close()
		}
		if gziVF != nil {
			_ = gziVF.Close()
		}
		if verr != nil {
			var fe *FileError
			if errors.As(verr, &fe) {
				return nil, &FileError{Code: fe.Code, FileName: name}
			}
			return nil, verr
		}

		trackType := "wig"
		switch format {
		case "bed":
			trackType = "annotation"
		case "vcf":
			trackType = "variant"
		case "cfasta", "bfa":
			trackType = "cfasta"
		}
		tr := Track{
			Name:               EscapeTrackName(name),
			Type:               trackType,
			Format:             format,
			URL:                dataVF.canonical,
			IndexURL:           idxCanonical,
			CompressedIndexURL: gziCanonical,
			Indexed:            idxCanonical != "" || format == "bigwig" || format == "bfa",
		}
		if format == "bedgraph" && idxCanonical != "" {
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
