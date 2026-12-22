package viewer

import (
	"context"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

var (
	bigWigExtRe     = regexp.MustCompile(`(?i)\.(bw|bigwig)$`)
	bedExtRe        = regexp.MustCompile(`(?i)\.bed(\.gz)?$`)
	bedGraphExtRe   = regexp.MustCompile(`(?i)\.bedgraph(\.gz)?$`)
	compressedExtRe = regexp.MustCompile(`(?i)\.(gz|bgz|zip|bz2|xz)$`)
)

// SupplementalTracks validates and prepares user-supplied BED, bedGraph, and bigWig overlay tracks.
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

type supplementalTrackOptions struct {
	reference        map[string]int64
	sessionFasta     string
	configPath       string
	expandPath       func(string) string
	trackPath        PathAuthorizer
	checkOnlineOnly  OnlineOnlyFunc
	resolveReference ReferenceResolverFunc
}

func supplementalTracksWithReference(
	ctx context.Context,
	paths []string,
	reference map[string]int64,
	expandPath func(string) string,
	checkOnlineOnly OnlineOnlyFunc,
) ([]Track, error) {
	return supplementalTracksWithOptions(ctx, paths, supplementalTrackOptions{
		reference:       reference,
		expandPath:      expandPath,
		checkOnlineOnly: checkOnlineOnly,
	})
}

func validateAlignmentReference(
	ctx context.Context,
	trackPath string,
	name string,
	opts supplementalTrackOptions,
) error {
	if opts.resolveReference == nil {
		return &FileError{Code: "headerToolMissing", FileName: name}
	}
	resolved, err := opts.resolveReference(ctx, ReferenceArgs(trackPath, opts.configPath, false, ""))
	if err != nil {
		var herr *auth.HTTPError
		if errors.As(err, &herr) {
			return herr
		}
		return &FileError{Code: "headerToolMissing", FileName: name}
	}
	if resolved == nil {
		return &FileError{Code: "trackContigs", FileName: name}
	}
	if resolved.Problem != "" {
		probFile := resolved.FileName
		if probFile == "" {
			probFile = name
		}
		return &FileError{Code: resolved.Problem, FileName: probFile}
	}
	if resolved.Fasta == "" {
		return &FileError{Code: "trackContigs", FileName: name}
	}
	if opts.sessionFasta != "" {
		same, serr := SameViewerOutput(opts.sessionFasta, resolved.Fasta)
		if serr != nil || !same {
			return &FileError{Code: "trackContigs", FileName: name}
		}
	}
	return nil
}

func supplementalTracksWithOptions(
	ctx context.Context,
	paths []string,
	opts supplementalTrackOptions,
) ([]Track, error) {
	if len(paths) == 0 {
		return nil, nil
	}
	reference := opts.reference
	if reference == nil {
		reference = map[string]int64{}
	}

	tracks := make([]Track, 0, len(paths))
	for _, requested := range paths {
		file := requested
		if opts.expandPath != nil {
			file = opts.expandPath(requested)
		}
		name := filepath.Base(file)
		dataVF, err := openLocalViewerFile(ctx, file, opts.trackPath, false, false, opts.checkOnlineOnly)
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
		case strings.HasSuffix(lower, ".bam"):
			format = "bam"
		case strings.HasSuffix(lower, ".cram"):
			format = "cram"
		case bigWigExtRe.MatchString(lower):
			format = "bigwig"
		case bedExtRe.MatchString(lower):
			format = "bed"
		case bedGraphExtRe.MatchString(lower):
			format = "bedgraph"
		case vcfBgzipRe.MatchString(lower):
			format = "vcf"
		case cfastaFileRe.MatchString(lower):
			if strings.HasSuffix(lower, ".bfa") || strings.HasSuffix(lower, ".bfa.gz") || strings.HasSuffix(lower, ".bfa.bgz") {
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
		if format == "bam" || format == "cram" {
			var candidates []string
			if format == "bam" {
				stem := file[:len(file)-4]
				candidates = []string{file + ".bai", stem + ".bai", file + ".csi"}
			} else {
				stem := file[:len(file)-5]
				candidates = []string{file + ".crai", stem + ".crai"}
			}
			for _, candidate := range candidates {
				ivf, ierr := openLocalViewerFile(ctx, candidate, opts.trackPath, false, false, opts.checkOnlineOnly)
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
				return nil, &FileError{Code: "indexMissing", FileName: name}
			}
		} else if format == "cfasta" || format == "bfa" {
			if format == "cfasta" {
				ivf, ierr := openLocalViewerFile(ctx, file+".fai", opts.trackPath, false, false, opts.checkOnlineOnly)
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
			if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
				gvf, gerr := openLocalViewerFile(ctx, file+".gzi", opts.trackPath, false, false, opts.checkOnlineOnly)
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
				ivf, ierr := openLocalViewerFile(ctx, candidate, opts.trackPath, false, false, opts.checkOnlineOnly)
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
		if format == "bam" || format == "cram" {
			verr = validateAlignmentReference(ctx, dataVF.canonical, name, opts)
		} else if format != "vcf" && format != "cfasta" && format != "bfa" {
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
		case "bam", "cram":
			trackType = "alignment"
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

// AddLibraryTrackOptions configures AddLibraryTrack for appending a track to an open session.
type AddLibraryTrackOptions struct {
	SessionID        string
	Path             string
	Library          LibraryConfig
	Files            *FileStore
	TrackPath        PathAuthorizer
	ExpandPath       func(string) string
	CheckOnlineOnly  OnlineOnlyFunc
	ResolveReference ReferenceResolverFunc
}

// AddTrackResult is returned by POST /api/viewer/add-track.
type AddTrackResult struct {
	Track    *Track `json:"track,omitempty"`
	Problem  string `json:"problem,omitempty"`
	FileName string `json:"fileName,omitempty"`
}

// AddLibraryTrack validates and grants one local library track onto an existing viewer session.
func AddLibraryTrack(ctx context.Context, opts AddLibraryTrackOptions) (AddTrackResult, error) {
	if pathHasDotDot(opts.Path) {
		return AddTrackResult{}, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	expanded := opts.Path
	if opts.ExpandPath != nil {
		expanded = opts.ExpandPath(opts.Path)
	}
	authorize := opts.TrackPath
	if authorize == nil {
		authorize = opts.Files.TrackAuthorizerFor(opts.SessionID, opts.Library.Key)
	}
	if authorize == nil {
		authorize = func(file string) (string, error) {
			return GuardedViewerPath(file, opts.Library.GenomeRoots)
		}
	}
	if _, err := authorize(expanded); err != nil {
		if IsMissingViewerPath(err) {
			return AddTrackResult{Problem: "trackMissing", FileName: filepath.Base(expanded)}, nil
		}
		return AddTrackResult{}, err
	}
	refMap := opts.Files.ReferenceFor(opts.SessionID, opts.Library.Key)
	sessionFasta := opts.Files.ReferenceFastaFor(opts.SessionID, opts.Library.Key)
	optionalOnlineCheck := memoizeOnlineOnlyChecker(opts.CheckOnlineOnly)
	resolved, err := supplementalTracksWithOptions(ctx, []string{expanded}, supplementalTrackOptions{
		reference:        refMap,
		sessionFasta:     sessionFasta,
		configPath:       opts.Library.ConfigPath,
		trackPath:        authorize,
		checkOnlineOnly:  optionalOnlineCheck,
		resolveReference: opts.ResolveReference,
	})
	if err != nil {
		var fe *FileError
		if errors.As(err, &fe) {
			return AddTrackResult{Problem: fe.Code, FileName: fe.FileName}, nil
		}
		return AddTrackResult{}, err
	}
	if len(resolved) == 0 {
		return AddTrackResult{Problem: "trackUnsupported", FileName: filepath.Base(expanded)}, nil
	}
	tr := resolved[0]
	localFiles := []string{tr.URL}
	if tr.IndexURL != "" {
		localFiles = append(localFiles, tr.IndexURL)
	}
	if tr.CompressedIndexURL != "" {
		localFiles = append(localFiles, tr.CompressedIndexURL)
	}
	grant, err := opts.Files.AddTrackFiles(ctx, opts.SessionID, opts.Library.Key, localFiles, authorize)
	if err != nil {
		return AddTrackResult{}, err
	}
	u := grant.URLs[tr.URL]
	if tr.Type == "cfasta" {
		u = strings.Replace(u, "/viewer-data/", "/viewer-cfasta/", 1)
	}
	var idxU, gziU string
	if tr.IndexURL != "" {
		idxU = grant.URLs[tr.IndexURL]
	}
	if tr.CompressedIndexURL != "" {
		gziU = grant.URLs[tr.CompressedIndexURL]
	}
	out := Track{
		Name:               tr.Name,
		Type:               tr.Type,
		Format:             tr.Format,
		URL:                u,
		IndexURL:           idxU,
		CompressedIndexURL: gziU,
		Headers:            grant.Headers,
		Indexed:            tr.Indexed,
		ReferenceLengths:   tr.ReferenceLengths,
	}
	return AddTrackResult{Track: &out}, nil
}
