package library

import (
	"bytes"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"unicode"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

const headerTemplateMaxBytes = 4096

var (
	separatorsRe = regexp.MustCompile(`[\s._-]+`)

	categoryNames = map[string]struct{}{
		"align": {}, "aligned": {}, "alignment": {}, "alignments": {},
		"bam": {}, "bams": {}, "cram": {}, "crams": {}, "crai": {}, "bai": {},
		"fastq": {}, "fastqs": {}, "fq": {}, "reads": {},
		"raw": {}, "rawdata": {}, "raw_data": {}, "unaligned": {}, "ubam": {},
		"vcf": {}, "vcfs": {}, "gvcf": {}, "gvcfs": {}, "bcf": {},
		"variants": {}, "variant": {}, "calls": {}, "snp": {}, "snps": {},
		"indel": {}, "indels": {}, "snp_indel": {}, "cnv": {}, "cnvs": {},
		"sv": {}, "svs": {}, "str": {}, "strs": {},
		"mt": {}, "mtdna": {}, "chrm": {}, "ydna": {}, "chry": {},
		"lineage": {}, "haplogroup": {}, "haplogroups": {},
		"imputation": {}, "imputed": {}, "phased": {},
		"microarray": {}, "microarrays": {}, "array": {}, "arrays": {},
		"chip": {}, "chips": {}, "dna": {}, "dna_test": {}, "dna_tests": {},
		"23andme": {}, "ancestry": {}, "ancestrydna": {}, "myheritage": {},
		"ftdna": {}, "livingdna": {}, "living_dna": {}, "nucleus": {},
		"other": {}, "others": {}, "misc": {}, "extra": {}, "extras": {},
		"old": {}, "archive": {}, "archives": {}, "backup": {}, "backups": {},
		"original": {}, "originals": {}, "data": {}, "files": {},
		"download": {}, "downloads": {}, "upload": {}, "uploads": {},
		"result": {}, "results": {}, "output": {}, "outputs": {}, "out": {},
		"analysis": {}, "analyses": {}, "report": {}, "reports": {},
		"qc": {}, "stats": {}, "logs": {}, "log": {}, "work": {},
		"tmp": {}, "temp": {}, "cache": {}, "scratch": {},
		"vep": {}, "vep_output": {}, "pharmcat": {}, "pcat": {},
		"annotation": {}, "annotations": {}, "annotated": {},
		"trio": {}, "family": {},
		"reference": {}, "references": {}, "ref": {}, "refs": {},
		"genome": {}, "genomes": {}, "wgs": {}, "wes": {},
		"exome": {}, "sequencing": {},
		"people": {}, "persons": {}, "person": {}, "samples": {},
		"sample": {}, "individuals": {}, "genetics": {}, "mygenomes": {},
		"microarray_singlets": {},
	}

	categoryPatternRe = regexp.MustCompile(
		`^(?:work|original|vep|wgse|wgsextract)(?:_|$)` +
			`|^(?:run|batch|lane)_?\d+$` +
			`|^l00\d$` +
			`|_(?:out|output|outputs|results?|work|tmp|vep|annotated)$` +
			`|^v\d+(?:_\d+)*$` +
			`|^(?:19|20)\d\d_(?:0[1-9]|1[0-2])(?:_(?:0[1-9]|[12]\d|3[01]))?$` +
			`|^(?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$` +
			`|^[0-9a-f]{8}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{12}$`,
	)

	cacheOrDigestRe = regexp.MustCompile(`^(?:[0-9a-f]{24,}|(?:.*_)?caches?|pycache)$`)

	toolOutputFolders = map[string]struct{}{
		"pharmcat":   {},
		"pcat":       {},
		"vep_output": {},
		"wgsev6":     {},
	}

	peopleContainers = map[string]struct{}{
		"people":              {},
		"persons":             {},
		"samples":             {},
		"individuals":         {},
		"mygenomes":           {},
		"microarray_singlets": {},
	}

	referenceFolderNames = map[string]struct{}{
		"reflib":            {},
		"ref_library":       {},
		"reference_library": {},
		"reference":         {},
		"references":        {},
	}

	headerTemplateNameRe = regexp.MustCompile(`^(?:23andme|ancestry|ftdna|myheritage|livingdna)_[a-z0-9_]+\.(?:txt|csv)$`)
)

// FolderKey normalizes a folder name without case or separator distinctions,
// matching core/mygenomes/not_genomes.py:folder_key().
func FolderKey(name string) string {
	lower := strings.ToLower(name)
	return strings.Trim(separatorsRe.ReplaceAllString(lower, "_"), "_")
}

// IsCacheOrDigest reports whether name looks like a cache or hex digest directory.
func IsCacheOrDigest(name string) bool {
	return cacheOrDigestRe.MatchString(FolderKey(name))
}

// IsCategory reports whether a directory name describes contents, provenance,
// or processing rather than a person.
func IsCategory(name string) bool {
	key := FolderKey(name)
	if key == "" {
		return true
	}
	if _, ok := categoryNames[key]; ok {
		return true
	}
	return categoryPatternRe.MatchString(key) || cacheOrDigestRe.MatchString(key)
}

// UnownedProcessingFolder reports whether a directory name is an unowned processing folder.
func UnownedProcessingFolder(name string) bool {
	if IsCacheOrDigest(name) {
		return true
	}
	_, ok := toolOutputFolders[FolderKey(name)]
	return ok
}

// IsPeopleContainer reports whether folderPath is a container holding per-person folders.
func IsPeopleContainer(folderPath string) bool {
	_, ok := peopleContainers[FolderKey(filepath.Base(folderPath))]
	return ok
}

// PersonFolder returns the nearest ancestor from folder up to root that names
// a person, or ("", false) when every candidate is a category folder.
func PersonFolder(folder, root string) (string, bool) {
	cleanFolder := filepath.Clean(folder)
	cleanRoot := filepath.Clean(root)
	if !isPathWithinRoot(cleanFolder, cleanRoot) {
		return "", false
	}

	var candidates []string
	cur := cleanFolder
	for {
		candidates = append(candidates, cur)
		if cur == cleanRoot {
			break
		}
		parent := filepath.Dir(cur)
		if parent == cur || !isPathWithinRoot(parent, cleanRoot) {
			break
		}
		cur = parent
	}

	// Tool-specific run directories are not people; only an ancestor above them can own files.
	for i := len(candidates) - 1; i >= 0; i-- {
		if _, isTool := toolOutputFolders[FolderKey(filepath.Base(candidates[i]))]; isTool {
			candidates = candidates[i+1:]
			break
		}
	}

	for _, candidate := range candidates {
		if !isPathWithinRoot(candidate, cleanRoot) {
			break
		}
		if !IsCategory(filepath.Base(candidate)) {
			return candidate, true
		}
		if candidate == cleanRoot {
			break
		}
	}
	return "", false
}

// DisplayName formats a person folder name for display (e.g. "ken-mcdonald" -> "Ken McDonald"),
// preserving names that already contain mixed case.
func DisplayName(folder string) string {
	words := strings.Fields(separatorsRe.ReplaceAllString(folder, " "))
	if len(words) == 0 {
		return folder
	}
	hasUpper, hasLower := false, false
	for _, r := range folder {
		if unicode.IsUpper(r) {
			hasUpper = true
		} else if unicode.IsLower(r) {
			hasLower = true
		}
	}
	if hasUpper && hasLower {
		return strings.Join(words, " ")
	}
	out := make([]string, len(words))
	for i, w := range words {
		out[i] = capitalizeWord(w)
	}
	return strings.Join(out, " ")
}

func capitalizeWord(word string) string {
	lower := strings.ToLower(word)
	runes := []rune(lower)
	if len(runes) == 0 {
		return lower
	}
	if strings.HasPrefix(lower, "mc") && len(runes) > 2 && unicode.IsLetter(runes[2]) {
		runes[0] = 'M'
		runes[2] = unicode.ToUpper(runes[2])
		return string(runes)
	}
	runes[0] = unicode.ToUpper(runes[0])
	return string(runes)
}

// IsReferenceFolder reports whether dirFD (named folderName) is a reference library
// or raw template folder using strictly confined child-stat lookups (no symlinks followed).
func IsReferenceFolder(dirFD *os.File, folderName string) bool {
	isRef, _, _ := isReferenceFolderChecked(dirFD, folderName, nil)
	return isRef
}

// isReferenceFolderChecked is like IsReferenceFolder, except it calls allowChild(childName)
// before statting any child marker ("genomes", "downloads", "ref", "microarray").
// If allowChild returns (false, nil), that child is not statted and blocked=true is returned.
func isReferenceFolderChecked(
	dirFD *os.File,
	folderName string,
	allowChild func(childName string) (bool, error),
) (isRef bool, blocked bool, err error) {
	key := FolderKey(folderName)
	if key == "raw_file_templates" {
		return true, false, nil
	}
	if _, ok := referenceFolderNames[key]; !ok {
		return false, false, nil
	}
	if dirFD == nil {
		return false, false, nil
	}
	if allowChild != nil {
		ok, aerr := allowChild("genomes")
		if aerr != nil {
			return false, false, aerr
		}
		if !ok {
			return false, true, nil
		}
	}
	genomesMeta, serr := confined.StatChildNoFollow(dirFD, "genomes")
	if serr != nil || !genomesMeta.IsDir || genomesMeta.IsSymlink {
		return false, false, nil
	}
	for _, marker := range []string{"downloads", "ref", "microarray"} {
		if allowChild != nil {
			ok, aerr := allowChild(marker)
			if aerr != nil {
				return false, false, aerr
			}
			if !ok {
				return false, true, nil
			}
		}
		if m, merr := confined.StatChildNoFollow(dirFD, marker); merr == nil && m.IsDir && !m.IsSymlink {
			return true, false, nil
		}
	}
	return false, false, nil
}

// MayBeHeaderTemplate reports whether a file in parentName is named like a shipped
// microarray raw header template.
func MayBeHeaderTemplate(parentName, fileName string) bool {
	pkey := FolderKey(parentName)
	if pkey != "head" && pkey != "header" {
		return false
	}
	return headerTemplateNameRe.MatchString(strings.ToLower(fileName))
}

// IsHeaderOnlyMicroarray reports whether a small microarray head holds only
// comments and column headers with no marker rows.
func IsHeaderOnlyMicroarray(head []byte) bool {
	for _, line := range bytes.Split(head, []byte{'\n'}) {
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) == 0 || bytes.HasPrefix(trimmed, []byte{'#'}) {
			continue
		}
		cleaned := bytes.ReplaceAll(trimmed, []byte{'"'}, nil)
		cleaned = bytes.ReplaceAll(cleaned, []byte{','}, []byte{'\t'})
		cols := bytes.Fields(bytes.ToLower(cleaned))
		hasRSID, hasChrom, hasPos := false, false, false
		for _, c := range cols {
			switch string(c) {
			case "rsid":
				hasRSID = true
			case "chromosome":
				hasChrom = true
			case "position":
				hasPos = true
			}
		}
		if !(hasRSID && hasChrom && hasPos) {
			return false
		}
	}
	return true
}

// IsVisibleName matches _visible() in src/wgsextract_cli/server/library.py.
// Skips hidden files/dirs (including .wgse-* / quarantine), editor backups, and temp artifacts.
func IsVisibleName(name string) bool {
	lower := strings.ToLower(name)
	if lower == "" || lower == "tmp" || lower == "temp" {
		return false
	}
	for _, prefix := range []string{".", "~", "tmp-", "tmp_", "temp-", "temp_"} {
		if strings.HasPrefix(lower, prefix) {
			return false
		}
	}
	for _, suffix := range []string{"~", ".tmp", ".part", ".partial"} {
		if strings.HasSuffix(lower, suffix) {
			return false
		}
	}
	for _, marker := range []string{".tmp.", ".part.", ".partial.", ".temp."} {
		if strings.Contains(lower, marker) {
			return false
		}
	}
	return true
}

func isPathWithinRoot(path, root string) bool {
	rel, err := filepath.Rel(root, path)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func sexEvidenceSupported(s LibrarySex) bool {
	return (s.Value == "Male" || s.Value == "Female") && (s.Declared || s.Confidence != "low")
}

// SummarizePersonSex computes person-level sex evidence across a person's files
// (using the combine_sex rules from src/wgsextract_cli/core/quick_sex.py).
func SummarizePersonSex(person *LibraryPerson) {
	if person == nil {
		return
	}
	var facts []LibrarySex
	for _, f := range person.Files {
		if f.SexEvidence != nil {
			facts = append(facts, *f.SexEvidence)
		}
	}
	if len(facts) == 0 {
		person.SexEvidence = &LibrarySex{
			Value:      "Unknown",
			Method:     "no conclusive sex evidence across files",
			Confidence: "low",
			Declared:   false,
		}
		return
	}
	var declared []LibrarySex
	for _, item := range facts {
		if item.Declared {
			declared = append(declared, item)
		}
	}
	relevant := declared
	if len(relevant) == 0 {
		for _, item := range facts {
			if sexEvidenceSupported(item) {
				relevant = append(relevant, item)
			}
		}
	}
	if len(relevant) > 0 {
		firstVal := relevant[0].Value
		for _, item := range relevant[1:] {
			if item.Value != firstVal {
				person.SexEvidence = &LibrarySex{
					Value:      "Unknown",
					Method:     "files disagree about sample sex",
					Confidence: "low",
					Declared:   false,
				}
				return
			}
		}
		best := relevant[0]
		for _, item := range relevant[1:] {
			if item.Confidence == "high" && best.Confidence != "high" {
				best = item
			}
		}
		cp := best
		person.SexEvidence = &cp
		return
	}
	if len(facts) == 1 {
		cp := facts[0]
		person.SexEvidence = &cp
		return
	}
	person.SexEvidence = &LibrarySex{
		Value:      "Unknown",
		Method:     "no conclusive sex evidence across files",
		Confidence: "low",
		Declared:   false,
	}
}
