package viewer

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"syscall"
)

type annotationSpec struct {
	name    string
	trkType string
	format  string
	pattern func(tokens string) *regexp.Regexp
}

var (
	annotationBuildTokens = map[string]string{
		"hg19": "hg19|grch37",
		"hg38": "hg38|grch38",
		"t2t":  "t2t|chm13",
	}

	annotationSpecs = []annotationSpec{
		{name: "dbSNP", trkType: "variant", format: "vcf", pattern: func(t string) *regexp.Regexp {
			return regexp.MustCompile(`(?i)^dbsnp.*(?:` + t + `).*\.vcf\.(?:gz|bgz)$`)
		}},
		{name: "rsIDs", trkType: "annotation", format: "rsid-tab", pattern: func(t string) *regexp.Regexp { return regexp.MustCompile(`(?i)^all_snps_(?:` + t + `)_ref\.tab\.gz$`) }},
		{name: "ClinVar", trkType: "variant", format: "vcf", pattern: func(t string) *regexp.Regexp {
			return regexp.MustCompile(`(?i)^clinvar.*(?:` + t + `).*\.vcf\.(?:gz|bgz)$`)
		}},
		{name: "PharmGKB", trkType: "annotation", format: "pharmgkb-tsv", pattern: func(t string) *regexp.Regexp { return regexp.MustCompile(`(?i)^pharmgkb.*(?:` + t + `).*\.tsv\.gz$`) }},
		{name: "PharmGKB", trkType: "variant", format: "vcf", pattern: func(t string) *regexp.Regexp {
			return regexp.MustCompile(`(?i)^pharmgkb.*(?:` + t + `).*\.vcf\.(?:gz|bgz)$`)
		}},
		{name: "gnomAD", trkType: "variant", format: "vcf", pattern: func(t string) *regexp.Regexp {
			return regexp.MustCompile(`(?i)^gnomad.*(?:` + t + `).*\.vcf\.(?:bgz|gz)$`)
		}},
		{name: "PhyloP", trkType: "wig", format: "bigwig", pattern: func(t string) *regexp.Regexp {
			return regexp.MustCompile(`(?i)^phylop.*(?:` + t + `).*\.(?:bw|bigwig)$`)
		}},
		{name: "GERP", trkType: "wig", format: "bigwig", pattern: func(t string) *regexp.Regexp { return regexp.MustCompile(`(?i)^gerp.*(?:` + t + `).*\.(?:bw|bigwig)$`) }},
	}
)

func annotationBuild(reference map[string]int64, knownBuild string) string {
	if knownBuild != "" {
		return knownBuild
	}
	var chr1 []int64
	for name, length := range reference {
		if name == "chr1" || name == "1" {
			chr1 = append(chr1, length)
		}
	}
	if len(chr1) == 1 && chr1[0] == 248387328 {
		return "t2t"
	}
	return ""
}

func listDirNames(dir string) ([]string, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		if IsMissingViewerPath(err) || os.IsPermission(err) || err == syscall.EACCES {
			return nil, nil
		}
		return nil, err
	}
	names := make([]string, len(entries))
	for i, e := range entries {
		names[i] = e.Name()
	}
	sort.Strings(names)
	return names, nil
}

func openGuardedTabixIndex(ctx context.Context, file, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) (*verifiedFile, error) {
	for _, candidate := range []string{file + ".tbi", file + ".csi"} {
		vf, err := openGuardedViewerFile(ctx, candidate, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
		if err == nil {
			return vf, nil
		}
		if IsMissingViewerPath(err) {
			continue
		}
		// Non-missing refusal (e.g. online-only, symlink outside root) skips this candidate.
		return nil, nil
	}
	return nil, nil
}

// InstalledAnnotations auto-discovers installed, indexed, build-matched annotation tracks
// in the reference library without opening online-only files.
// Matches installedViewerAnnotations in gui/app/web/src/server/viewer-annotations.ts.
func InstalledAnnotations(ctx context.Context, fasta, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) ([]Track, error) {
	metadata, err := ReferenceMetadata(fasta)
	if err != nil || metadata == nil {
		return nil, err
	}
	return installedAnnotationsWithMetadata(ctx, metadata, referenceRoot, checkOnlineOnly)
}

func installedAnnotationsWithMetadata(ctx context.Context, metadata *RefMetadata, referenceRoot string, checkOnlineOnly OnlineOnlyFunc) ([]Track, error) {
	if metadata == nil {
		return nil, nil
	}
	build := annotationBuild(metadata.Reference, metadata.Build)
	tokens := annotationBuildTokens[build]
	if build == "" || tokens == "" {
		return nil, nil
	}

	searchDirs := []string{
		filepath.Join(referenceRoot, "downloads"),
		filepath.Join(referenceRoot, "ref"),
		filepath.Join(referenceRoot, "microarray"),
		referenceRoot,
		filepath.Join(referenceRoot, "downloads", build),
		filepath.Join(referenceRoot, "ref", build),
		filepath.Join(referenceRoot, "microarray", build),
	}

	type dirListing struct {
		dir   string
		names []string
	}
	listings := make([]dirListing, len(searchDirs))
	for i, dir := range searchDirs {
		names, lerr := listDirNames(dir)
		if lerr != nil {
			return nil, lerr
		}
		listings[i] = dirListing{dir: dir, names: names}
	}

	var tracks []Track
	seenNames := make(map[string]struct{})
	for _, spec := range annotationSpecs {
		if _, seen := seenNames[spec.name]; seen {
			continue
		}
		re := spec.pattern(tokens)
		var found *Track
		for _, listing := range listings {
			for _, entry := range listing.names {
				if !re.MatchString(entry) {
					continue
				}
				file := filepath.Join(listing.dir, entry)
				dataVF, gerr := openGuardedViewerFile(ctx, file, []string{referenceRoot}, false, false, checkOnlineOnly, nil)
				if gerr != nil {
					continue
				}
				var indexVF *verifiedFile
				if spec.format != "bigwig" {
					ivf, ierr := openGuardedTabixIndex(ctx, file, referenceRoot, checkOnlineOnly)
					if ierr != nil || ivf == nil {
						_ = dataVF.Close()
						continue
					}
					indexVF = ivf
				}
				var idxFile *os.File
				var idxSize int64
				var idxCanonical string
				if indexVF != nil {
					idxFile = indexVF.file
					idxSize = indexVF.meta.Size
					idxCanonical = indexVF.canonical
				}
				valid := ValidateReferenceAnnotationHandles(dataVF.file, dataVF.meta.Size, spec.format, idxFile, idxSize, metadata.Reference)
				_ = dataVF.Close()
				if indexVF != nil {
					_ = indexVF.Close()
				}
				if !valid {
					continue
				}
				found = &Track{
					Name:     spec.name,
					Type:     spec.trkType,
					Format:   spec.format,
					URL:      dataVF.canonical,
					IndexURL: idxCanonical,
					Indexed:  true,
				}
				break
			}
			if found != nil {
				break
			}
		}
		if found != nil {
			seenNames[spec.name] = struct{}{}
			tracks = append(tracks, *found)
		}
	}
	return tracks, nil
}
