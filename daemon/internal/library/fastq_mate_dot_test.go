package library

import (
	"strings"
	"testing"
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
		if !areFastqMates(pair[0], pair[1]) {
			t.Errorf("rejected pair %v", pair)
		}
	}
	if primarySlotForFile(KindFASTQ, "run.R2.sample.R1.fastq.gz") != "fastq_r1" {
		t.Error("run marker determined the read slot")
	}
	if areFastqMates("run.R1.sample.R1.fastq.gz", "run.R2.sample.R1.fastq.gz") {
		t.Error("paired two dot-delimited read 1 files from different runs")
	}
	if areFastqMates("run.R1.sample_1.fastq.gz", "run.R2.sample_1.fastq.gz") {
		t.Error("paired two read 1 files from different runs")
	}
}
