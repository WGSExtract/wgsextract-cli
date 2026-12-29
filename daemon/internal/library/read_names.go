package library

import (
	"path/filepath"
	"regexp"
	"strings"
)

var readSuffixes = []string{".subreads.bam", ".fastq.bgzf", ".fastq.bz2", ".fastq.ora", ".fastq.bgz", ".fastq.gz", ".ccs.bam", ".fq.bgzf", ".fq.bz2", ".fq.bgz", ".fq.gz", ".fastq", ".cram", ".bam", ".sam", ".fq"}
var readTokens = regexp.MustCompile(`[^._-]+`)
var trailingReadMate = regexp.MustCompile(`(^|[._-])([12])([._-][0-9]{3})?$`)

func readNameParts(filePath string) (role, family, extension string) {
	name := strings.ToLower(filepath.Base(filePath))
	for _, ext := range readSuffixes {
		if strings.HasSuffix(name, ext) {
			extension = ext
			break
		}
	}
	stem := strings.TrimSuffix(name, extension)
	if extension == ".ccs.bam" || extension == ".subreads.bam" {
		return "pacbio_reads", stem, extension
	}
	if extension == ".bam" || extension == ".cram" || extension == ".sam" {
		return "alignment", stem, extension
	}
	markerEnd := -1
	for _, bounds := range readTokens.FindAllStringIndex(stem, -1) {
		token := stem[bounds[0]:bounds[1]]
		if token == "r1" || token == "r2" || token == "read1" || token == "read2" {
			markerEnd = bounds[1]
		}
	}
	if match := trailingReadMate.FindStringSubmatchIndex(stem); match != nil {
		role = "r" + stem[match[4]:match[5]]
		family = stem[:match[4]] + "#" + stem[match[5]:]
		// Trim Galore repeats the same mate in R1_val_1 / R2_val_2.
		// Earlier run tokens remain part of the family.
		if markerEnd >= 0 && markerEnd <= match[4] && stem[markerEnd:match[4]] == "_val_" && stem[markerEnd-1] == stem[match[4]] {
			family = family[:markerEnd-1] + "#" + family[markerEnd:]
		}
		return role, family, extension
	}
	if markerEnd >= 0 {
		return "r" + stem[markerEnd-1:markerEnd], stem[:markerEnd-1] + "#" + stem[markerEnd:], extension
	}
	return "unlabelled", stem, extension
}
