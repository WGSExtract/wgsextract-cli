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
	role = "unlabelled"
	family = readTokens.ReplaceAllStringFunc(stem, func(token string) string {
		if token == "r1" || token == "read1" {
			role = "r1"
			return token[:len(token)-1] + "#"
		}
		if token == "r2" || token == "read2" {
			role = "r2"
			return token[:len(token)-1] + "#"
		}
		return token
	})
	if match := trailingReadMate.FindStringSubmatchIndex(family); match != nil {
		if role == "unlabelled" {
			role = "r" + family[match[4]:match[5]]
		}
		family = family[:match[4]] + "#" + family[match[5]:]
	}
	return role, family, extension
}
