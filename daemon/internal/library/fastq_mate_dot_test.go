package library

import (
	"testing"
)

func TestFastqMateCandidateDotDelimited(t *testing.T) {
	for _, pair := range [][2]string{{"sample.r1.fastq.gz", "sample.r2.fastq.gz"}, {"sample.r2.fastq.gz", "sample.r1.fastq.gz"}} {
		if got, ok := fastqMateCandidate(pair[0]); !ok || got != pair[1] {
			t.Fatalf("mate of %s = %q, %v", pair[0], got, ok)
		}
	}
}
