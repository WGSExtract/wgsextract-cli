package library

import (
	"strings"
	"testing"

	"github.com/WGSExtract/wgsextract-cli/daemon/internal/confined"
)

func TestFastqMateCandidateDotDelimited(t *testing.T) {
	for _, pair := range [][2]string{
		{"sample.R1.fastq.gz", "sample.R2.fastq.gz"},
		{"run.R1.sample.R1.fastq.gz", "run.R1.sample.R2.fastq.gz"},
		{"run.R2.sample.R1.fastq.gz", "run.R2.sample.R2.fastq.gz"},
		{"sample_R1.fastq.gz", "sample_R2.fastq.gz"},
		{"sample_R1_001.fastq.gz", "sample_R2_001.fastq.gz"},
		{"sample_1.fastq.gz", "sample_2.fastq.gz"},
		{"run.R1.sample_R1.fastq.gz", "run.R1.sample_R2.fastq.gz"},
		{"run.R1.sample_R1_001.fastq.gz", "run.R1.sample_R2_001.fastq.gz"},
		{"run.R1.sample_1.fastq.gz", "run.R1.sample_2.fastq.gz"},
		{"run.R2.sample_R1.fastq.gz", "run.R2.sample_R2.fastq.gz"},
		{"run.R2.sample_R1_001.fastq.gz", "run.R2.sample_R2_001.fastq.gz"},
		{"run.R2.sample_1.fastq.gz", "run.R2.sample_2.fastq.gz"},
	} {
		for i, name := range pair {
			want := strings.ToLower(pair[1-i])
			if got, ok := fastqMateCandidate(strings.ToLower(name)); !ok || got != want {
				t.Errorf("mate of %s = %q, %v; want %q", name, got, ok, want)
			}
		}
		result := resolveReadSet(readRequest{Candidates: []*readCandidate{
			readCandidateFromMeta(pair[0], OriginLab, confined.FileMeta{IsRegular: true}),
			readCandidateFromMeta(pair[1], OriginLab, confined.FileMeta{IsRegular: true}),
		}})
		if result.Status != "complete_pair" || result.Selected.R1.Path != pair[0] || result.Selected.R2.Path != pair[1] {
			t.Errorf("rejected pair %v: %#v", pair, result)
		}
	}
	if primarySlotForFile(KindFASTQ, "run.R2.sample.R1.fastq.gz") != "fastq_r1" {
		t.Error("run marker determined the read slot")
	}
	for _, pair := range [][2]string{
		{"run.R1.sample.R1.fastq.gz", "run.R2.sample.R1.fastq.gz"},
		{"run.R1.sample_1.fastq.gz", "run.R2.sample_1.fastq.gz"},
		{"run.R1.sample.R1.fastq.gz", "run.R2.sample.R2.fastq.gz"},
	} {
		result := resolveReadSet(readRequest{Candidates: []*readCandidate{
			readCandidateFromMeta(pair[0], OriginLab, confined.FileMeta{IsRegular: true}),
			readCandidateFromMeta(pair[1], OriginLab, confined.FileMeta{IsRegular: true}),
		}})
		if result.Status == "complete_pair" {
			t.Errorf("paired reads from different runs: %v", pair)
		}
	}
}
