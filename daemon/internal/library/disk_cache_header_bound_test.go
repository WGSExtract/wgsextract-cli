package library

import (
	"strings"
	"testing"
)

func TestMarshalBoundedDiskCacheOversizedSingleHeader(t *testing.T) {
	payload := diskScanCachePayload{Headers: []diskHeaderEntry{{Info: inspectedFile{VariantHeader: &VariantHeader{Inputs: []string{strings.Repeat("&", 3<<20) + ".vcf", "small.vcf"}}}}}}
	data, fits := marshalBoundedDiskCache(&payload)
	if !fits || len(data) > maxDiskCacheBytes {
		t.Fatalf("last optional header not trimmed: fits=%v size=%d", fits, len(data))
	}
}
