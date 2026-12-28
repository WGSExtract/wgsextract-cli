package library

import (
	"strings"
	"testing"
)

func TestFastqMateCandidateDotDelimited(t *testing.T) {
	for _, pair := range [][2]string{
		{"sample.R1.fastq.gz", "sample.R2.fastq.gz"},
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
	if areFastqMates("run.R1.sample_1.fastq.gz", "run.R2.sample_1.fastq.gz") {
		t.Error("paired two read 1 files from different runs")
	}
}
