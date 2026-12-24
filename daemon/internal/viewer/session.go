package viewer

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/auth"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
)

// LibraryConfig holds the resolved library directories and cache/invalidation key for the active bundle.
type LibraryConfig struct {
	ConfigPath     string
	Roots          []string
	ReferenceRoot  string
	ReferenceRoots []string
	GenomeRoots    []string
	Key            string
}

// ReferenceResult is the typed JSON result returned by scripts/viewer-reference.{sh,ps1}.
type ReferenceResult struct {
	Problem         string   `json:"problem,omitempty"`
	FileName        string   `json:"fileName,omitempty"`
	OnlineOnlyPaths []string `json:"onlineOnlyPaths,omitempty"`
	Fasta           string   `json:"fasta,omitempty"`
	Locus           string   `json:"locus,omitempty"`
	MitoOrigin      string   `json:"mitoOrigin,omitempty"`
}

// ReferenceResolverFunc resolves the matching local reference FASTA and default locus for a track.
type ReferenceResolverFunc func(ctx context.Context, args []string) (*ReferenceResult, error)

// OpenLibraryOptions configures OpenLibraryViewer.
type OpenLibraryOptions struct {
	Requested          string
	Locus              string
	TrackPaths         []string
	Build              string
	Library            LibraryConfig
	Files              *FileStore
	Scope              PathAuthorizer
	ApprovedOnlineOnly []string
	ExpandPath         func(string) string
	CheckOnlineOnly    OnlineOnlyFunc
	ResolveReference   ReferenceResolverFunc
	VerifyTrack        TrackVerifier
}

type libraryTrack struct {
	input           string
	index           string
	compressedIndex string
	format          string
}

// ReferenceArgs builds the argument vector for scripts/viewer-reference.{sh,ps1}.
func ReferenceArgs(input, config string, mitoOrigin bool, approvedOnlineOnlyFile string) []string {
	args := []string{input, config}
	if mitoOrigin {
		args = append(args, "--mito-origin")
	}
	if approvedOnlineOnlyFile != "" {
		args = append(args, "--approved-online-only-file", approvedOnlineOnlyFile)
	}
	return args
}

// WithApprovedOnlineOnlyFile writes approvedOnlineOnly into a private 0700/0600 temp JSON file
// so long approval sets stay below Windows's 32,767-char argv limit, and removes it on return.
func WithApprovedOnlineOnlyFile[T any](approvedOnlineOnly []string, run func(approvalsFile string) (T, error)) (T, error) {
	if len(approvedOnlineOnly) == 0 {
		return run("")
	}
	var zero T
	dir, err := os.MkdirTemp("", "wgsextract-gui-viewer-approvals-")
	if err != nil {
		return zero, err
	}
	if runtime.GOOS != "windows" {
		_ = os.Chmod(dir, 0o700)
	}
	defer func() {
		_ = os.RemoveAll(dir)
	}()

	approvalsFile := filepath.Join(dir, "approvals.json")
	payload, err := json.Marshal(approvedOnlineOnly)
	if err != nil {
		return zero, err
	}
	f, err := os.OpenFile(approvalsFile, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return zero, err
	}
	_, werr := f.Write(payload)
	cerr := f.Close()
	if werr != nil {
		return zero, werr
	}
	if cerr != nil {
		return zero, cerr
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(approvalsFile, 0o600); err != nil {
			return zero, err
		}
	}
	return run(approvalsFile)
}

func memoizeOnlineOnlyChecker(fn OnlineOnlyFunc) OnlineOnlyFunc {
	if fn == nil {
		return nil
	}
	var mu sync.Mutex
	cache := make(map[string]bool)
	return func(ctx context.Context, filePath string) (bool, error) {
		mu.Lock()
		if cached, ok := cache[filePath]; ok {
			mu.Unlock()
			return cached, nil
		}
		mu.Unlock()
		online, err := fn(ctx, filePath)
		if err != nil {
			return true, err
		}
		mu.Lock()
		cache[filePath] = online
		mu.Unlock()
		return online, nil
	}
}

func firstExistingFile(candidates []string) (string, error) {
	var found string
	var statErr error
	scopeErr := dataless.WithoutRecall(func() error {
		for _, candidate := range candidates {
			st, err := os.Stat(candidate)
			if err == nil && st.Mode().IsRegular() {
				found = candidate
				return nil
			}
			if err != nil && !IsMissingViewerPath(err) {
				statErr = err
				return nil
			}
		}
		return nil
	})
	if scopeErr != nil {
		return "", scopeErr
	}
	return found, statErr
}

func resolveLibraryTrack(
	input string,
	library LibraryConfig,
	expandPath func(string) string,
	scope PathAuthorizer,
) (*libraryTrack, *ProblemResult, error) {
	if pathHasDotDot(input) {
		return nil, nil, &auth.HTTPError{Status: http.StatusForbidden, Message: outsideLibrariesMessage}
	}
	if expandPath != nil {
		input = expandPath(input)
	}
	authorize := scope
	if authorize == nil {
		authorize = func(file string) (string, error) {
			return GuardedViewerPath(file, library.GenomeRoots)
		}
	}
	if _, err := authorize(input); err != nil {
		return nil, nil, err
	}

	lower := strings.ToLower(input)
	var format string
	switch {
	case strings.HasSuffix(lower, ".bam"):
		format = "bam"
	case strings.HasSuffix(lower, ".cram"):
		format = "cram"
	case vcfBgzipRe.MatchString(lower):
		format = "vcf"
	case cfastaFileRe.MatchString(lower):
		if strings.HasSuffix(lower, ".bfa") || strings.HasSuffix(lower, ".bfa.gz") || strings.HasSuffix(lower, ".bfa.bgz") {
			format = "bfa"
		} else {
			format = "cfasta"
		}
	default:
		return nil, &ProblemResult{Problem: "unsupportedFile", FileName: filepath.Base(input)}, nil
	}

	var index string
	var compressedIndex string
	if format == "cfasta" || format == "bfa" {
		if format == "cfasta" {
			found, err := firstExistingFile([]string{input + ".fai"})
			if err != nil {
				return nil, nil, err
			}
			if found == "" {
				return nil, &ProblemResult{Problem: "indexMissing", FileName: filepath.Base(input)}, nil
			}
			if _, err := authorize(found); err != nil {
				return nil, nil, err
			}
			index = found
		}
		if strings.HasSuffix(lower, ".gz") || strings.HasSuffix(lower, ".bgz") {
			found, err := firstExistingFile([]string{input + ".gzi"})
			if err != nil {
				return nil, nil, err
			}
			if found == "" {
				return nil, &ProblemResult{Problem: "indexMissing", FileName: filepath.Base(input)}, nil
			}
			if _, err := authorize(found); err != nil {
				return nil, nil, err
			}
			compressedIndex = found
		}
		return &libraryTrack{input: input, index: index, compressedIndex: compressedIndex, format: format}, nil, nil
	}

	var candidates []string
	switch format {
	case "bam":
		stem := input[:len(input)-4]
		candidates = []string{input + ".bai", stem + ".bai", input + ".csi"}
	case "cram":
		stem := input[:len(input)-5]
		candidates = []string{input + ".crai", stem + ".crai"}
	default:
		candidates = []string{input + ".tbi", input + ".csi"}
	}

	var err error
	index, err = firstExistingFile(candidates)
	if err != nil {
		return nil, nil, err
	}
	if index == "" {
		return nil, &ProblemResult{Problem: "indexMissing", FileName: filepath.Base(input)}, nil
	}
	if _, err := authorize(index); err != nil {
		return nil, nil, err
	}
	return &libraryTrack{input: input, index: index, format: format}, nil, nil
}

// CheckLibraryTracks preflights up to 16 result-row sample paths without granting any bytes.
func CheckLibraryTracks(inputs []string, library LibraryConfig, expandPath func(string) string) (map[string]TrackCheckEntry, error) {
	results := make(map[string]TrackCheckEntry, len(inputs))
	for _, input := range inputs {
		fileName := filepath.Base(input)
		_, prob, err := resolveLibraryTrack(input, library, expandPath, nil)
		if err != nil {
			if IsMissingViewerPath(err) {
				results[input] = TrackCheckEntry{Problem: "rowTrackMissing", FileName: fileName}
				continue
			}
			var herr *auth.HTTPError
			if errors.As(err, &herr) && herr.Status == http.StatusForbidden {
				results[input] = TrackCheckEntry{Problem: "rowOutsideLibrary", FileName: fileName}
				continue
			}
			return nil, err
		}
		if prob != nil {
			code := prob.Problem
			if code == "indexMissing" {
				code = "rowIndexMissing"
			}
			results[input] = TrackCheckEntry{Problem: code, FileName: fileName}
			continue
		}
		results[input] = TrackCheckEntry{OK: true}
	}
	return results, nil
}

// OpenLibraryViewer opens a local genome viewer session, resolving reference metadata,
// optional offline annotation tables, supplemental tracks, and revocable scoped byte grants.
func OpenLibraryViewer(ctx context.Context, opts OpenLibraryOptions) (OpenResult, error) {
	trimmedLocus := strings.TrimSpace(opts.Locus)
	var initialRsid string
	var position string
	if rsidQueryRe.MatchString(trimmedLocus) {
		initialRsid = trimmedLocus
	} else if trimmedLocus != "" {
		loc, err := LocalViewerLocus(trimmedLocus)
		if err != nil {
			var fe *FileError
			if errors.As(err, &fe) {
				return OpenResult{Problem: &ProblemResult{Problem: fe.Code}}, nil
			}
			return OpenResult{}, err
		}
		position = loc
	}

	scope := opts.Scope
	if scope == nil {
		scope = LocalViewerPath
	}

	track, prob, err := resolveLibraryTrack(opts.Requested, opts.Library, opts.ExpandPath, scope)
	if err != nil {
		return OpenResult{}, err
	}
	if prob != nil {
		return OpenResult{Problem: prob}, nil
	}

	if opts.ResolveReference == nil {
		return OpenResult{Problem: &ProblemResult{Problem: "headerToolMissing"}}, nil
	}
	rcrs := strings.HasPrefix(strings.ToLower(position), strings.ToLower(RCRSContig)+":")
	resolved, err := WithApprovedOnlineOnlyFile(opts.ApprovedOnlineOnly, func(approvalsFile string) (*ReferenceResult, error) {
		args := ReferenceArgs(track.input, opts.Library.ConfigPath, rcrs, approvalsFile)
		return opts.ResolveReference(ctx, args)
	})
	if err != nil {
		var herr *auth.HTTPError
		if errors.As(err, &herr) {
			return OpenResult{}, herr
		}
		return OpenResult{Problem: &ProblemResult{Problem: "headerToolMissing"}}, nil
	}
	if resolved == nil {
		return OpenResult{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Invalid local reference result."}
	}
	if resolved.Problem != "" {
		return OpenResult{
			Problem: &ProblemResult{
				Problem:         resolved.Problem,
				FileName:        resolved.FileName,
				OnlineOnlyPaths: resolved.OnlineOnlyPaths,
			},
		}, nil
	}
	if resolved.Fasta == "" || resolved.Locus == "" {
		return OpenResult{}, &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Invalid local reference result."}
	}
	if rcrs && resolved.MitoOrigin != "rCRS" {
		return OpenResult{Problem: &ProblemResult{Problem: "mitoNotRcrs"}}, nil
	}

	fasta := resolved.Fasta
	fai := fasta + ".fai"
	var gzi string
	if strings.HasSuffix(strings.ToLower(fasta), ".gz") {
		gzi = fasta + ".gzi"
	}

	if existing, err := firstExistingFile([]string{fai}); err != nil {
		return OpenResult{}, err
	} else if existing == "" {
		return OpenResult{Problem: &ProblemResult{Problem: "referenceIndexMissing", FileName: filepath.Base(fasta)}}, nil
	}
	if gzi != "" {
		if existing, err := firstExistingFile([]string{gzi}); err != nil {
			return OpenResult{}, err
		} else if existing == "" {
			return OpenResult{Problem: &ProblemResult{Problem: "referenceCompressedIndexMissing", FileName: filepath.Base(fasta)}}, nil
		}
	}

	// Exact-file online-only approvals apply ONLY to the primary track/index and named reference files;
	// approving them never approves auto-discovered optional tables, annotation tracks, or added tracks.
	eligibleApproved := make([]string, 0, len(opts.ApprovedOnlineOnly))
	if len(opts.ApprovedOnlineOnly) > 0 {
		primaryAllowed := make(map[string]struct{}, 10)
		for _, p := range []string{track.input, track.index, track.compressedIndex, fasta, fai, gzi} {
			if p == "" {
				continue
			}
			primaryAllowed[p] = struct{}{}
			cleaned := filepath.Clean(p)
			primaryAllowed[cleaned] = struct{}{}
			if canon, cerr := canonicalPathNoRecall(cleaned); cerr == nil && canon != "" {
				primaryAllowed[canon] = struct{}{}
			}
		}
		seenApproved := make(map[string]struct{}, len(opts.ApprovedOnlineOnly))
		for _, raw := range opts.ApprovedOnlineOnly {
			cleaned := filepath.Clean(raw)
			matched := false
			if _, ok := primaryAllowed[raw]; ok {
				matched = true
			} else if _, ok := primaryAllowed[cleaned]; ok {
				matched = true
			} else if canon, cerr := canonicalPathNoRecall(cleaned); cerr == nil && canon != "" {
				_, matched = primaryAllowed[canon]
			}
			if matched {
				if _, dup := seenApproved[cleaned]; !dup {
					seenApproved[cleaned] = struct{}{}
					eligibleApproved = append(eligibleApproved, cleaned)
				}
			}
		}
	}
	eligibleApprovedSet := buildExactApprovedSet(eligibleApproved)

	if _, err := GuardedViewerPath(fasta, opts.Library.ReferenceRoots); err != nil {
		return OpenResult{}, err
	}
	faiApproved := isPathApprovedOnlineOnly(eligibleApprovedSet, fai)
	faiVF, err := openGuardedViewerFile(ctx, fai, opts.Library.ReferenceRoots, false, faiApproved, opts.CheckOnlineOnly, nil)
	if err != nil {
		return OpenResult{}, mapViewerOpenError(err, fai)
	}
	metadata, err := parseReferenceMetadataFromFile(faiVF.file, faiVF.meta.Size, faiApproved)
	_ = faiVF.Close()
	if err != nil {
		return OpenResult{}, err
	}

	// Approving the track or named reference files never approves auto-discovered optional
	// tables, annotation tracks, or added tracks.
	optionalOnlineCheck := memoizeOnlineOnlyChecker(opts.CheckOnlineOnly)
	genes, err := installedGenesWithMetadata(ctx, metadata, opts.Library.ReferenceRoot, optionalOnlineCheck)
	if err != nil {
		return OpenResult{}, err
	}
	cytobands, err := installedCytobandsWithMetadata(ctx, metadata, opts.Library.ReferenceRoot, optionalOnlineCheck)
	if err != nil {
		return OpenResult{}, err
	}
	transcripts, err := installedTranscriptsWithMetadata(ctx, metadata, opts.Library.ReferenceRoot, optionalOnlineCheck)
	if err != nil {
		return OpenResult{}, err
	}
	annotations, err := installedAnnotationsWithMetadata(ctx, metadata, opts.Library.ReferenceRoot, optionalOnlineCheck)
	if err != nil {
		return OpenResult{}, err
	}
	rsidStatus, rsidIndex, err := installedRsidIndexWithMetadata(ctx, metadata, opts.Library.ReferenceRoot, optionalOnlineCheck)
	if err != nil {
		return OpenResult{}, err
	}

	if initialRsid != "" {
		if rsidIndex == nil {
			return OpenResult{Problem: &ProblemResult{Problem: "invalidLocus"}}, nil
		}
		found := LookupRsid(rsidIndex, initialRsid, opts.Library.ReferenceRoots)
		if found.Problem != "" {
			return OpenResult{Problem: &ProblemResult{Problem: found.Problem}}, nil
		}
		position = found.Locus
	} else if position != "" {
		if opts.Build != "" && (metadata == nil || metadata.Build != opts.Build) {
			return OpenResult{Problem: &ProblemResult{Problem: "buildMismatch"}}, nil
		}
		if metadata != nil {
			mapped, probCode := ReferenceLocus(position, metadata.Reference)
			if probCode != "" {
				return OpenResult{Problem: &ProblemResult{Problem: probCode}}, nil
			}
			position = mapped
		}
	}
	if position == "" {
		loc, lerr := LocalViewerLocus(resolved.Locus)
		if lerr != nil {
			var fe *FileError
			if errors.As(lerr, &fe) {
				return OpenResult{Problem: &ProblemResult{Problem: fe.Code}}, nil
			}
			return OpenResult{}, lerr
		}
		position = loc
	}

	var refMap map[string]int64
	if metadata != nil {
		refMap = metadata.Reference
	}
	supplemental, err := supplementalTracksWithOptions(ctx, opts.TrackPaths, supplementalTrackOptions{
		reference:        refMap,
		sessionFasta:     fasta,
		configPath:       opts.Library.ConfigPath,
		expandPath:       opts.ExpandPath,
		trackPath:        scope,
		checkOnlineOnly:  optionalOnlineCheck,
		resolveReference: opts.ResolveReference,
	})
	if err != nil {
		var fe *FileError
		if errors.As(err, &fe) {
			return OpenResult{Problem: &ProblemResult{Problem: fe.Code, FileName: fe.FileName}}, nil
		}
		return OpenResult{}, err
	}

	extraTracks := make([]Track, 0, len(supplemental)+len(annotations))
	extraTracks = append(extraTracks, supplemental...)
	extraTracks = append(extraTracks, annotations...)

	guardedFiles := []string{fasta, fai}
	if gzi != "" {
		guardedFiles = append(guardedFiles, gzi)
	}
	if transcripts.URL != "" && transcripts.IndexURL != "" {
		guardedFiles = append(guardedFiles, transcripts.URL, transcripts.IndexURL)
	}
	for _, tr := range annotations {
		guardedFiles = append(guardedFiles, tr.URL)
		if tr.IndexURL != "" {
			guardedFiles = append(guardedFiles, tr.IndexURL)
		}
	}

	localFiles := []string{track.input}
	if track.index != "" {
		localFiles = append(localFiles, track.index)
	}
	if track.compressedIndex != "" {
		localFiles = append(localFiles, track.compressedIndex)
	}
	for _, tr := range supplemental {
		localFiles = append(localFiles, tr.URL)
		if tr.IndexURL != "" {
			localFiles = append(localFiles, tr.IndexURL)
		}
		if tr.CompressedIndexURL != "" {
			localFiles = append(localFiles, tr.CompressedIndexURL)
		}
	}

	grant, err := opts.Files.GrantWithOptions(ctx, GrantOptions{
		ReferenceFiles:     guardedFiles,
		Roots:              opts.Library.ReferenceRoots,
		RootKey:            opts.Library.Key,
		TrackFiles:         localFiles,
		RsidIndex:          rsidIndex,
		Reference:          refMap,
		ReferenceFasta:     fasta,
		TrackPath:          scope,
		ApprovedOnlineOnly: eligibleApproved,
		CheckOnlineOnly:    opts.CheckOnlineOnly,
		VerifyTrack:        opts.VerifyTrack,
	})
	if err != nil {
		return OpenResult{}, err
	}

	urlFor := func(file string) (string, error) {
		v, ok := grant.URLs[file]
		if !ok || v == "" {
			return "", &auth.HTTPError{Status: http.StatusInternalServerError, Message: "Missing viewer file grant."}
		}
		return v, nil
	}

	fastaURL, err := urlFor(fasta)
	if err != nil {
		return OpenResult{}, err
	}
	faiURL, err := urlFor(fai)
	if err != nil {
		return OpenResult{}, err
	}
	var gziURL string
	if gzi != "" {
		gziURL, err = urlFor(gzi)
		if err != nil {
			return OpenResult{}, err
		}
	}

	primaryURL, err := urlFor(track.input)
	if err != nil {
		return OpenResult{}, err
	}
	var primaryIdxURL string
	if track.index != "" {
		primaryIdxURL, err = urlFor(track.index)
		if err != nil {
			return OpenResult{}, err
		}
	}
	var primaryGziURL string
	if track.compressedIndex != "" {
		primaryGziURL, err = urlFor(track.compressedIndex)
		if err != nil {
			return OpenResult{}, err
		}
	}

	primaryType := "alignment"
	switch track.format {
	case "vcf":
		primaryType = "variant"
	case "cfasta", "bfa":
		primaryType = "cfasta"
		primaryURL = strings.Replace(primaryURL, "/viewer-data/", "/viewer-cfasta/", 1)
	}

	sessionTracks := make([]Track, 0, 1+len(extraTracks))
	sessionTracks = append(sessionTracks, Track{
		Name:               EscapeTrackName(filepath.Base(track.input)),
		Format:             track.format,
		Type:               primaryType,
		Indexed:            true,
		URL:                primaryURL,
		IndexURL:           primaryIdxURL,
		CompressedIndexURL: primaryGziURL,
		Headers:            grant.Headers,
	})
	for _, tr := range extraTracks {
		u, uerr := urlFor(tr.URL)
		if uerr != nil {
			return OpenResult{}, uerr
		}
		if tr.Type == "cfasta" {
			u = strings.Replace(u, "/viewer-data/", "/viewer-cfasta/", 1)
		}
		var idxU string
		if tr.IndexURL != "" {
			idxU, uerr = urlFor(tr.IndexURL)
			if uerr != nil {
				return OpenResult{}, uerr
			}
		}
		var gziU string
		if tr.CompressedIndexURL != "" {
			gziU, uerr = urlFor(tr.CompressedIndexURL)
			if uerr != nil {
				return OpenResult{}, uerr
			}
		}
		sessionTracks = append(sessionTracks, Track{
			Name:               tr.Name,
			Type:               tr.Type,
			Format:             tr.Format,
			URL:                u,
			IndexURL:           idxU,
			CompressedIndexURL: gziU,
			Headers:            grant.Headers,
			Indexed:            tr.Indexed,
			ReferenceLengths:   tr.ReferenceLengths,
		})
	}

	outTranscripts := &Transcripts{Notices: transcripts.Notices}
	if transcripts.URL != "" && transcripts.IndexURL != "" {
		tu, err1 := urlFor(transcripts.URL)
		ti, err2 := urlFor(transcripts.IndexURL)
		if err1 != nil {
			return OpenResult{}, err1
		}
		if err2 != nil {
			return OpenResult{}, err2
		}
		outTranscripts = &Transcripts{
			URL:      tu,
			IndexURL: ti,
			Headers:  grant.Headers,
			Notices:  []TranscriptNotice{},
		}
	}

	return OpenResult{
		Session: &Session{
			ID:    grant.ID,
			Locus: position,
			Files: Files{
				Genes:       genes,
				Cytobands:   cytobands,
				Transcripts: outTranscripts,
				Rsids:       &rsidStatus,
				Reference: Reference{
					ID:                 "local",
					Name:               filepath.Base(fasta),
					FastaURL:           fastaURL,
					IndexURL:           faiURL,
					CompressedIndexURL: gziURL,
					Headers:            grant.Headers,
					WholeGenomeView:    false,
				},
				Tracks: sessionTracks,
			},
		},
	}, nil
}
