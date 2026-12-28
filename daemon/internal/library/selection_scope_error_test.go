package library

import (
	"context"
	"errors"
	"github.com/WGSExtract/wgsextract-cli/daemon/internal/dataless"
	"path/filepath"
	"testing"
)

func TestResolveGenomeSelectionThreadPolicyFailure(t *testing.T) {
	root := realTempDir(t)
	writeFile(t, filepath.Join(root, "sample.vcf"), []byte("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1\t.\tA\tC\t.\tPASS\t.\n"))
	svc := NewService(Options{AllowedRoots: []string{root}})
	defer svc.Close()
	failure := errors.New("injected thread policy setup failure")
	defer dataless.SetThreadPolicyHookForTest(func(int32, func() error) error { return failure })()
	if got, err := svc.ResolveGenomeSelection(context.Background(), PathID(root), "sample.vcf"); !errors.Is(err, failure) {
		t.Fatalf("selection = %+v, %v; want setup error", got, err)
	}
}
