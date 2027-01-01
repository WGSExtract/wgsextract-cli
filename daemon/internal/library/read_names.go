package library

import (
	"path/filepath"
	"regexp"
	"strings"
)

var readSuffixes = []string{".subreads.bam", ".fastq.bgzf", ".fastq.bz2", ".fastq.ora", ".fastq.bgz", ".fastq.gz", ".ccs.bam", ".fq.bgzf", ".fq.bz2", ".fq.bgz", ".fq.gz", ".fastq", ".cram", ".bam", ".sam", ".fq"}
var readTokens = regexp.MustCompile(`[^._-]+`)
var trailingReadMate = regexp.MustCompile(`(^|[._-])([12])([._-][0-9]{3})?$`)
var trimGaloreReadMate = regexp.MustCompile(`^([._-][0-9]{3})?_val_$`)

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
		// A number directly after R1/R2 is a chunk, not a second mate token.
		if markerEnd >= 0 && match[4]-markerEnd == 1 && strings.ContainsAny(stem[markerEnd:match[4]], "._-") {
			return "r" + stem[markerEnd-1:markerEnd], stem[:markerEnd-1] + "#" + stem[markerEnd:], extension
		}
		role = "r" + stem[match[4]:match[5]]
		family = stem[:match[4]] + "#" + stem[match[5]:]
		// Trim Galore repeats the mate after an optional three-digit chunk.
		// Earlier run tokens remain part of the family.
		if markerEnd >= 0 && markerEnd <= match[4] && trimGaloreReadMate.MatchString(stem[markerEnd:match[4]]) && stem[markerEnd-1] == stem[match[4]] {
			family = family[:markerEnd-1] + "#" + family[markerEnd:]
		}
		return role, family, extension
	}
	if markerEnd >= 0 {
		return "r" + stem[markerEnd-1:markerEnd], stem[:markerEnd-1] + "#" + stem[markerEnd:], extension
	}
	return "unlabelled", stem, extension
}

var numericRepeat = regexp.MustCompile(`^(.+)[._-]([12])([._-][0-9]{3})?_val_#$`)
var explicitReadEnd = regexp.MustCompile(`(^|[._-])(r|read)[12]$`)

type repeatKey struct{ folder, family string }
type repeatMember struct {
	index           int
	role, extension string
	matches         bool
}

type numericRepeatGroups map[repeatKey][]repeatMember

// Count all spellings before pairing. A mismatched repeat can be a literal
// sample number, so neither it nor a duplicate may be discarded.
func (groups numericRepeatGroups) add(index int, folder, family, role, extension string) {
	if extension == "" || (role != "r1" && role != "r2") || !strings.HasSuffix(family, "_val_#") {
		return
	}
	m := numericRepeat.FindStringSubmatchIndex(family)
	if m == nil || explicitReadEnd.MatchString(family[:m[3]]) {
		return // A number immediately after R1/R2 is a chunk.
	}
	key := repeatKey{folder, family[:m[4]] + "#" + family[m[5]:]}
	groups[key] = append(groups[key], repeatMember{index, role, extension, family[m[4]] == role[1]})
}

// mates returns R1 -> R2 indices for discovery only.
func (groups numericRepeatGroups) mates() map[int]int {
	mates := map[int]int{}
	for _, group := range groups {
		if len(group) != 2 {
			continue
		}
		a, b := group[0], group[1]
		if a.role == "r2" {
			a, b = b, a
		}
		if a.matches && b.matches && a.role != b.role && a.extension == b.extension {
			mates[a.index] = b.index
		}
	}
	return mates
}
